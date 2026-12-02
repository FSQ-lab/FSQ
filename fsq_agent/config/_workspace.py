# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import hashlib
import os
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from fsq_agent.config._paths import _set_hidden_best_effort
from fsq_agent.config._user_provider import _WRITE_LOCK, _atomic_write, _register_workspace, _user_config_lock, _user_config_root, list_workspace_registry
from fsq_agent.models import (
    ConfigurationError,
    IOSWorkspaceTarget,
    MacOSWorkspaceTarget,
    WebWorkspaceTarget,
    WindowsWorkspaceTarget,
    WorkspaceConfig,
    WorkspacePlatformCreateInput,
    WorkspacePlatformStatus,
    WorkspaceRegistryEntry,
    WorkspaceStatus,
    web_executable_matches_channel,
)

SUPPORTED_PLATFORMS = ("android", "web", "windows", "macos", "ios")
WORKSPACE_CONFIG_DIRECTORY = Path(".fsq/config")
_QUICK_TEST_WORKSPACE = "quick-test"
_QUICK_TEST_SANDBOX_LEASE = "wsb-sandbox.json"
WEB_CHANNEL_EXECUTABLE_NAMES = {
    "chromium": {"chromium", "chromium.exe", "chromium-browser"},
    "chrome": {"chrome", "chrome.exe", "google chrome", "google-chrome", "google-chrome-stable"},
    "chrome-beta": {"chrome", "chrome.exe", "google chrome beta", "google-chrome-beta"},
    "chrome-dev": {"chrome", "chrome.exe", "google chrome dev", "google-chrome-unstable"},
    "chrome-canary": {"chrome", "chrome.exe", "google chrome canary"},
    "msedge": {"msedge", "msedge.exe", "microsoft edge"},
    "msedge-beta": {"msedge", "msedge.exe", "microsoft edge beta"},
    "msedge-dev": {"msedge", "msedge.exe", "microsoft edge dev"},
    "msedge-canary": {"msedge", "msedge.exe", "microsoft edge canary"},
}
CHROME_EXECUTABLE_NAMES = WEB_CHANNEL_EXECUTABLE_NAMES["chrome"]


def _is_macos_app_bundle_or_executable(path: Path) -> bool:
    return (path.is_dir() and path.suffix.casefold() == ".app") or (path.is_file() and (os.name == "nt" or os.access(path, os.X_OK)))


def _is_ios_app_bundle_or_ipa(path: Path) -> bool:
    expanded = path.expanduser()
    if not expanded.is_absolute() or "." in expanded.parts or ".." in expanded.parts:
        return False
    suffix = expanded.suffix.casefold()
    if suffix not in {".app", ".ipa"}:
        return False
    current = Path(expanded.anchor)
    try:
        if current.is_symlink():
            return False
        for part in expanded.parts[1:]:
            current /= part
            if current.is_symlink():
                return False
        if suffix == ".app":
            plist = expanded / "Info.plist"
            return expanded.is_dir() and not plist.is_symlink() and plist.is_file() and os.access(plist, os.R_OK)
        return expanded.is_file() and os.access(expanded, os.R_OK)
    except OSError:
        return False


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConfigurationError("Workspace configuration contains a duplicate YAML key.", context={"key": str(key)})
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _workspace_config_path(workspace_root: Path, platform: str) -> Path:
    if platform not in SUPPORTED_PLATFORMS:
        raise ConfigurationError("Unsupported workspace platform.", context={"platform": platform})
    return workspace_root / WORKSPACE_CONFIG_DIRECTORY / f"config.{platform}.yaml"


def load_workspace_config(workspace: str | Path, platform: str) -> tuple[WorkspaceConfig, Path, Path]:
    config, workspace_root, config_path, _ = _load_workspace_config_snapshot(workspace, platform)
    return config, workspace_root, config_path


def _load_workspace_config_snapshot(workspace: str | Path, platform: str) -> tuple[WorkspaceConfig, Path, Path, str]:
    requested_root = (Path.cwd() if workspace is None else Path(workspace)).expanduser()
    if requested_root.is_symlink():
        raise ConfigurationError(
            "Workspace root must not be a symbolic link.",
            context={"workspace": str(requested_root)},
        )
    workspace_root = requested_root.resolve()
    metadata_path = workspace_root / ".fsq"
    config_directory = workspace_root / WORKSPACE_CONFIG_DIRECTORY
    config_path = _workspace_config_path(workspace_root, platform)
    if metadata_path.is_symlink() or config_directory.is_symlink() or config_path.is_symlink() or not metadata_path.is_dir() or not config_directory.is_dir() or not config_path.is_file():
        raise ConfigurationError(
            "Directory is not an FSQ workspace. Create a workspace in Control Plane.",
            context={"workspace": str(workspace_root), "platform": platform, "config_path": str(config_path)},
        )
    try:
        source = config_path.read_bytes()
        data = yaml.load(source.decode("utf-8"), Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass rejects duplicate keys.
    except ConfigurationError:
        raise
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigurationError("Unable to read workspace configuration.", context={"path": str(config_path)}) from exc
    if not isinstance(data, dict):
        raise ConfigurationError("Workspace configuration must contain a YAML mapping.", context={"path": str(config_path)})
    try:
        config = WorkspaceConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigurationError("Invalid workspace configuration.", context={"errors": exc.errors(include_input=False)}) from exc
    configured_root = config.root_path.expanduser().resolve()
    if configured_root != workspace_root:
        raise ConfigurationError(
            "Workspace root_path does not identify the containing workspace.",
            context={"workspace": str(workspace_root), "configured_root": str(configured_root), "workspace_failure": "identity_conflict"},
        )
    if config.platform != platform:
        raise ConfigurationError(
            "Workspace platform does not match its configuration filename.",
            context={"platform": platform, "configured_platform": config.platform},
        )
    return config, workspace_root, config_path, _revision(source)


def _find_registry_entry(name: str, user_config_root: str | Path | None = None) -> WorkspaceRegistryEntry:
    normalized_name = name.strip().casefold()
    entry = next(
        (candidate for candidate in list_workspace_registry(user_config_root) if candidate.name.casefold() == normalized_name),
        None,
    )
    if entry is None:
        raise ConfigurationError("Workspace is not registered.", context={"name": name, "workspace_failure": "identity_unavailable"})
    return entry


def inspect_registered_workspace(name: str, user_config_root: str | Path | None = None, *, validate_target_paths: bool = True) -> WorkspaceStatus:
    entry = _find_registry_entry(name, user_config_root)
    root = entry.root_path
    if root.is_symlink() or not root.is_dir():
        return WorkspaceStatus(
            name=entry.name,
            root_path=root,
            status="unavailable",
            message="Workspace root is unavailable.",
            action="Restore the registered workspace root.",
        )
    config_directory = root / WORKSPACE_CONFIG_DIRECTORY
    if config_directory.is_symlink() or not config_directory.is_dir():
        legacy_path = root / ".fsq" / "config.yaml"
        message = "Legacy workspace configuration is unsupported." if legacy_path.is_file() else "No platform configuration is available."
        return WorkspaceStatus(
            name=entry.name,
            root_path=root,
            status="unavailable",
            message=message,
            action="Add a supported platform configuration.",
        )

    platforms: list[WorkspacePlatformStatus] = []
    available_count = 0
    unavailable_count = 0
    for platform in SUPPORTED_PLATFORMS:
        config_path = _workspace_config_path(root, platform)
        if not config_path.exists() and not config_path.is_symlink():
            continue
        try:
            config, _, loaded_path = load_workspace_config(root, platform)
            if config.name != entry.name or loaded_path.resolve() != config_path.resolve():
                raise ConfigurationError("Registered workspace identity does not match its configuration.")  # noqa: TRY301
            if validate_target_paths:
                _validate_target_paths(config)
        except ConfigurationError:
            unavailable_count += 1
            platforms.append(
                WorkspacePlatformStatus(
                    platform=platform,
                    config_path=config_path,
                    status="unavailable",
                    message="Platform configuration is unavailable.",
                    action=f"Repair config.{platform}.yaml manually.",
                )
            )
        else:
            available_count += 1
            platforms.append(
                WorkspacePlatformStatus(
                    platform=platform,
                    config_path=config_path,
                    status="available",
                    message="Platform configuration is available.",
                )
            )

    if available_count == 0:
        return WorkspaceStatus(
            name=entry.name,
            root_path=root,
            status="unavailable",
            message="No valid platform configuration is available.",
            action="Add or repair a supported platform configuration.",
            platforms=platforms,
        )
    if unavailable_count:
        return WorkspaceStatus(
            name=entry.name,
            root_path=root,
            status="partial",
            message="Some platform configurations are unavailable.",
            action="Repair unavailable platform configurations.",
            platforms=platforms,
        )
    return WorkspaceStatus(
        name=entry.name,
        root_path=root,
        status="available",
        message="Workspace is available.",
        platforms=platforms,
    )


def load_registered_workspace(
    name: str,
    platform: str,
    user_config_root: str | Path | None = None,
    *,
    allow_unavailable_target: bool = False,
) -> WorkspaceConfig:
    config, _ = _load_registered_workspace_snapshot(name, platform, user_config_root, allow_unavailable_target=allow_unavailable_target)
    return config


def _load_registered_workspace_snapshot(
    name: str,
    platform: str,
    user_config_root: str | Path | None = None,
    *,
    allow_unavailable_target: bool = False,
) -> tuple[WorkspaceConfig, str]:
    entry = _find_registry_entry(name, user_config_root)
    try:
        config, workspace_root, _, revision = _load_workspace_config_snapshot(entry.root_path, platform)
    except ConfigurationError as exc:
        raise ConfigurationError(
            "Workspace platform is unavailable.",
            context={"name": entry.name, "platform": platform, "workspace_failure": "configuration_conflict"},
        ) from exc
    if workspace_root != entry.root_path.resolve() or config.name != entry.name:
        raise ConfigurationError("Registered workspace identity does not match its configuration.", context={"name": entry.name, "workspace_failure": "identity_conflict"})
    if not (allow_unavailable_target and platform in {"macos", "ios"}):
        _validate_target_paths(config)
    return config, revision


def _select_workspace_root(selected: Path, name: str) -> tuple[Path, bool]:
    try:
        selected_is_empty = next(selected.iterdir(), None) is None
    except OSError as exc:
        raise ConfigurationError(
            "Unable to inspect workspace selected path.",
            context={"selected_path": str(selected)},
        ) from exc
    final_root = selected if selected_is_empty else selected / name
    if not selected_is_empty and (final_root.exists() or final_root.is_symlink()):
        raise ConfigurationError(
            "Workspace final path already exists.",
            context={"root_path": str(final_root), "workspace_failure": "identity_conflict"},
        )
    return final_root, selected_is_empty


def _exact_workspace_root_is_empty(root: Path, *, allow_sandbox_lease: bool) -> bool:
    entries = root.iterdir()
    entry = next(entries, None)
    if entry is None:
        return True
    if not allow_sandbox_lease or entry.name != _QUICK_TEST_SANDBOX_LEASE or next(entries, None) is not None:
        return False
    info = entry.lstat()
    return stat.S_ISREG(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _require_unregistered_workspace(name: str, root: Path, registered: Sequence[WorkspaceRegistryEntry]) -> None:
    if any(entry.name.casefold() == name.casefold() for entry in registered):
        raise ConfigurationError("A workspace with this name is already registered.", context={"name": name, "workspace_failure": "identity_conflict"})
    normalized_root = os.path.normcase(str(root.resolve()))
    if any(os.path.normcase(str(entry.root_path.resolve())) == normalized_root for entry in registered):
        raise ConfigurationError("This workspace path is already registered.", context={"root_path": str(root), "workspace_failure": "identity_conflict"})


def _workspace_mutation_lock(name: str, user_config_root: str | Path | None, selected: Path | None = None):
    user_root = _user_config_root(user_config_root)
    if (isinstance(name, str) and name.casefold() == _QUICK_TEST_WORKSPACE) or (selected is not None and selected.resolve() == (user_root / _QUICK_TEST_WORKSPACE).resolve()):
        return _user_config_lock(user_root)
    return _WRITE_LOCK


def _quick_test_root(user_config_root: str | Path | None) -> Path:
    root = _user_config_root(user_config_root) / _QUICK_TEST_WORKSPACE
    if not root.is_absolute() or any(path.is_symlink() for path in (root, *root.parents)):
        raise ConfigurationError("The Quick Test Workspace root is unsafe.", context={"workspace_failure": "unsafe_root"})
    return root.resolve()


def find_quick_test_workspace(user_config_root: str | Path | None = None) -> WorkspaceRegistryEntry | None:
    """Resolve the exact registered dedicated identity without creating or reading platform configuration."""
    root = _quick_test_root(user_config_root)
    entry = None
    for candidate in list_workspace_registry(user_config_root):
        same_name = candidate.name.casefold() == _QUICK_TEST_WORKSPACE
        same_root = candidate.root_path.resolve() == root
        if same_name != same_root:
            raise ConfigurationError("The Quick Test Workspace identity is conflicting.", context={"workspace_failure": "identity_conflict"})
        if same_name:
            entry = candidate
    if entry is not None and not root.is_dir():
        raise ConfigurationError("The registered Quick Test Workspace root is unavailable.", context={"workspace_failure": "identity_unavailable"})
    return entry


def seed_sandbox_quick_test_workspace(target: WindowsWorkspaceTarget, user_config_root: Path) -> str | None:
    """Seed the exact Quick Test Workspace using a Windows executable verified in the guest.

    An existing Windows platform is validated, never replaced; only a new publication returns a revision.
    """
    (config, _, _, revision), seeded = _initialize_quick_test_workspace("windows", target, user_config_root, guest_verified_windows_target=True)
    if seeded:
        return revision
    saved_target = config.target
    if isinstance(saved_target, WindowsWorkspaceTarget) and saved_target.launch_args:
        _parse_windows_launch_args(saved_target.launch_args)
    return None


def _quick_test_workspace_snapshot(platform: str, target: object, user_config_root: str | Path | None) -> tuple[WorkspaceConfig, Path, Path, str]:
    if target is not None:
        snapshot, _ = _initialize_quick_test_workspace(platform, target, user_config_root)
        return snapshot
    root = _quick_test_root(user_config_root)
    entry = find_quick_test_workspace(user_config_root)
    if entry is None:
        raise ConfigurationError("The Quick Test Workspace is not registered.", context={"workspace_failure": "identity_unavailable"})
    _validate_quick_test_layout(root, platform)
    return _read_quick_test_platform(root, platform, entry.name)


def _initialize_quick_test_workspace(
    platform: str, target: object, user_config_root: str | Path | None, *, guest_verified_windows_target: bool = False
) -> tuple[tuple[WorkspaceConfig, Path, Path, str], bool]:
    user_root = _user_config_root(user_config_root)
    root = _quick_test_root(user_root)
    with _user_config_lock(user_root):
        entry = find_quick_test_workspace(user_root)
        config_path = _workspace_config_path(root, platform)
        name = entry.name if entry is not None else _QUICK_TEST_WORKSPACE
        if entry is not None:
            _validate_quick_test_layout(root, platform)
            if config_path.exists() or config_path.is_symlink():
                return _read_quick_test_platform(root, platform, name), False

        seed = WorkspacePlatformCreateInput(platform=platform, target=target, env={})
        if isinstance(seed.target, WindowsWorkspaceTarget) and seed.target.launch_args:
            _parse_windows_launch_args(seed.target.launch_args)
        if entry is None:
            _create_workspace_at_root(
                root_path=root,
                name=name,
                platforms=[seed],
                user_config_root=user_root,
                allow_sandbox_lease=True,
                guest_verified_windows_target=guest_verified_windows_target,
            )
        else:
            if inspect_registered_workspace(name, user_root, validate_target_paths=False).status == "unavailable":
                raise ConfigurationError("The registered Quick Test Workspace identity is unavailable.", context={"workspace_failure": "identity_unavailable"})
            _add_workspace_platform(name=name, platform=platform, target=seed.target, env={}, user_config_root=user_root, guest_verified_windows_target=guest_verified_windows_target)

        return _read_quick_test_platform(root, platform, name), True


def _read_quick_test_platform(root: Path, platform: str, name: str) -> tuple[WorkspaceConfig, Path, Path, str]:
    try:
        snapshot = _load_workspace_config_snapshot(root, platform)
    except ConfigurationError as exc:
        reason = exc.context.get("workspace_failure", "configuration_conflict")
        raise ConfigurationError("The Quick Test Workspace platform is unavailable.", context={"workspace_failure": reason}) from exc
    if snapshot[0].name != name:
        raise ConfigurationError("The Quick Test Workspace platform identity is conflicting.", context={"workspace_failure": "identity_conflict"})
    return snapshot


def _validate_quick_test_layout(root: Path, platform: str) -> None:
    for managed_root in (root / ".fsq" / "runs", root / "cases", root / "knowledge"):
        for path in (managed_root, managed_root / platform):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ConfigurationError("The Quick Test Workspace managed directory is unsafe.", context={"workspace_failure": "configuration_conflict"})


def _parse_windows_launch_args(value: str) -> list[str]:
    try:
        return _split_windows_command_line(value)
    except ValueError as exc:
        raise ConfigurationError(
            "Windows workspace launch arguments could not be parsed.",
            context={"config_key": "target.launch_args", "error": str(exc), "workspace_failure": "configuration_conflict"},
        ) from exc


def _split_windows_command_line(value: str) -> list[str]:
    args: list[str] = []
    arg: list[str] = []
    in_quotes = False
    token_started = False
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char.isspace() and not in_quotes:
            if token_started:
                args.append("".join(arg))
                arg = []
                token_started = False
            index += 1
            continue
        if char == "\\":
            slash_start = index
            while index < length and value[index] == "\\":
                index += 1
            slash_count = index - slash_start
            if index < length and value[index] == '"':
                arg.extend("\\" * (slash_count // 2))
                if slash_count % 2:
                    arg.append('"')
                else:
                    in_quotes = not in_quotes
                token_started = True
                index += 1
                continue
            arg.extend("\\" * slash_count)
            token_started = True
            continue
        if char == '"':
            in_quotes = not in_quotes
            token_started = True
            index += 1
            continue
        arg.append(char)
        token_started = True
        index += 1
    if in_quotes:
        raise ValueError("No closing quotation")
    if token_started:
        args.append("".join(arg))
    return args


def create_workspace(
    *,
    selected_path: Path,
    name: str,
    platforms: Sequence[WorkspacePlatformCreateInput],
    user_config_root: str | Path | None = None,
) -> WorkspaceStatus:
    return _create_workspace(selected_path=selected_path, name=name, platforms=platforms, user_config_root=user_config_root)


def _create_workspace(
    *,
    selected_path: Path,
    name: str,
    platforms: Sequence[WorkspacePlatformCreateInput],
    user_config_root: str | Path | None = None,
    exact_root: bool = False,
    allow_sandbox_lease: bool = False,
    guest_verified_windows_target: bool = False,
) -> WorkspaceStatus:
    if not platforms:
        raise ConfigurationError("Workspace requires at least one platform configuration.")
    if len({platform.platform for platform in platforms}) != len(platforms):
        raise ConfigurationError("Workspace platform configurations must be unique.")
    selected = selected_path.expanduser()
    if not selected.is_absolute() or selected.is_symlink() or not selected.is_dir():
        raise ConfigurationError("Workspace selected path must be an existing directory.", context={"selected_path": str(selected), "workspace_failure": "unsafe_root"})
    selected = selected.resolve()
    try:
        validation_configs = [
            WorkspaceConfig(
                version=2,
                name=name,
                root_path=selected,
                platform=platform.platform,
                target=platform.target,
                env=platform.env,
            )
            for platform in platforms
        ]
    except ValidationError as exc:
        raise ConfigurationError("Invalid workspace configuration.", context={"errors": exc.errors(include_input=False)}) from exc
    normalized_name = validation_configs[0].name
    for config in validation_configs:
        _validate_target_paths(config, guest_verified_windows_target=guest_verified_windows_target)

    created_paths: list[Path] = []
    with _workspace_mutation_lock(normalized_name, user_config_root, selected):
        try:
            if exact_root:
                if not _exact_workspace_root_is_empty(selected, allow_sandbox_lease=allow_sandbox_lease):
                    raise ConfigurationError("The exact workspace root must be empty.", context={"workspace_failure": "identity_conflict"})  # noqa: TRY301 -- ordinary transaction rollback.
                final_root, selected_is_empty = selected, True
            else:
                final_root, selected_is_empty = _select_workspace_root(selected, normalized_name)
            registered = list_workspace_registry(user_config_root)
            _require_unregistered_workspace(normalized_name, final_root, registered)
            configs = [config.model_copy(update={"root_path": final_root}) for config in validation_configs]
            if not selected_is_empty:
                final_root.mkdir()
                created_paths.append(final_root)
            for directory in (final_root / ".fsq", final_root / WORKSPACE_CONFIG_DIRECTORY, final_root / ".fsq" / "runs"):
                _ensure_managed_directory(final_root, directory, created_paths)
            _set_hidden_best_effort(final_root / ".fsq")
            for config in configs:
                for directory in (
                    final_root / "cases" / config.platform,
                    final_root / "knowledge" / config.platform,
                    final_root / ".fsq" / "runs" / config.platform,
                ):
                    _ensure_managed_directory(final_root, directory, created_paths)
                project_path = final_root / "knowledge" / config.platform / "project.md"
                _atomic_write(project_path, b"")
                created_paths.append(project_path)
                config_path = _workspace_config_path(final_root, config.platform)
                _atomic_write(config_path, _workspace_yaml_bytes(config))
                created_paths.append(config_path)
                _restrict_workspace_config_permissions(config_path)
            _register_workspace(
                WorkspaceRegistryEntry(name=normalized_name, root_path=final_root),
                user_config_root,
            )
        except Exception:
            _rollback_created_paths(created_paths)
            raise
    return inspect_registered_workspace(normalized_name, user_config_root, validate_target_paths=not guest_verified_windows_target)


def create_workspace_at_root(
    *,
    root_path: Path,
    name: str,
    platforms: Sequence[WorkspacePlatformCreateInput],
    user_config_root: str | Path | None = None,
) -> WorkspaceStatus:
    """Create at exactly an absent or empty root, under the ordinary transaction."""
    return _create_workspace_at_root(root_path=root_path, name=name, platforms=platforms, user_config_root=user_config_root)


def _create_workspace_at_root(
    *,
    root_path: Path,
    name: str,
    platforms: Sequence[WorkspacePlatformCreateInput],
    user_config_root: str | Path | None,
    allow_sandbox_lease: bool = False,
    guest_verified_windows_target: bool = False,
) -> WorkspaceStatus:
    root = root_path.expanduser()
    if not root.is_absolute() or any(parent.is_symlink() for parent in (root, *root.parents)) or not root.parent.is_dir():
        raise ConfigurationError("The exact workspace root is unsafe or unavailable.", context={"workspace_failure": "unsafe_root"})
    with _workspace_mutation_lock(name, user_config_root, root):
        created = False
        try:
            if not root.exists():
                root.mkdir()
                created = True
            return _create_workspace(
                selected_path=root,
                name=name,
                platforms=platforms,
                user_config_root=user_config_root,
                exact_root=True,
                allow_sandbox_lease=allow_sandbox_lease,
                guest_verified_windows_target=guest_verified_windows_target,
            )
        except Exception:
            if created:
                try:
                    root.rmdir()
                except OSError:
                    pass
            raise


def add_workspace_platform(
    *,
    name: str,
    platform: str,
    target: object,
    env: Mapping[str, str],
    user_config_root: str | Path | None = None,
) -> WorkspaceConfig:
    return _add_workspace_platform(name=name, platform=platform, target=target, env=env, user_config_root=user_config_root)


def _add_workspace_platform(
    *,
    name: str,
    platform: str,
    target: object,
    env: Mapping[str, str],
    user_config_root: str | Path | None,
    guest_verified_windows_target: bool = False,
) -> WorkspaceConfig:
    with _workspace_mutation_lock(name, user_config_root):
        entry = _find_registry_entry(name, user_config_root)
        config_path = _workspace_config_path(entry.root_path, platform)
        config_directory = entry.root_path / WORKSPACE_CONFIG_DIRECTORY
        if config_path.exists() or config_path.is_symlink():
            raise ConfigurationError(
                "Workspace platform configuration already exists.",
                context={"name": entry.name, "platform": platform, "workspace_failure": "identity_conflict"},
            )
        if entry.root_path.is_symlink() or not entry.root_path.is_dir() or config_directory.is_symlink():
            raise ConfigurationError("Workspace root is unavailable.", context={"name": entry.name, "workspace_failure": "identity_unavailable"})
        try:
            candidate = WorkspaceConfig.model_validate(
                {
                    "version": 2,
                    "name": entry.name,
                    "root_path": entry.root_path,
                    "platform": platform,
                    "target": target,
                    "env": dict(env),
                }
            )
        except ValidationError as exc:
            raise ConfigurationError("Invalid workspace platform configuration.", context={"errors": exc.errors(include_input=False)}) from exc
        _validate_target_paths(candidate, guest_verified_windows_target=guest_verified_windows_target)
        created_paths: list[Path] = []
        try:
            for directory in (
                entry.root_path / ".fsq",
                config_directory,
                entry.root_path / "cases" / platform,
                entry.root_path / "knowledge" / platform,
                entry.root_path / ".fsq" / "runs" / platform,
            ):
                _ensure_managed_directory(entry.root_path, directory, created_paths)
            project_path = entry.root_path / "knowledge" / platform / "project.md"
            if not project_path.exists():
                _atomic_write(project_path, b"")
                created_paths.append(project_path)
            _atomic_write(config_path, _workspace_yaml_bytes(candidate))
            created_paths.append(config_path)
            _restrict_workspace_config_permissions(config_path)
        except Exception:
            _rollback_created_paths(created_paths)
            raise
        return candidate


def update_workspace_platform(
    *,
    name: str,
    platform: str,
    target: object,
    env: Mapping[str, str],
    expected_revision: str,
    user_config_root: str | Path | None = None,
) -> WorkspaceConfig:
    with _workspace_mutation_lock(name, user_config_root):
        current, current_revision = _load_registered_workspace_snapshot(name, platform, user_config_root, allow_unavailable_target=platform in {"macos", "ios"})
        config_path = _workspace_config_path(current.root_path, platform)
        if current_revision != expected_revision:
            raise ConfigurationError(
                "Workspace configuration changed since it was loaded.",
                context={"name": current.name, "platform": platform, "error_code": "workspace_conflict"},
            )
        candidate_data = current.model_dump(mode="python")
        candidate_data["target"] = target
        candidate_data["env"] = dict(env)
        try:
            candidate = WorkspaceConfig.model_validate(candidate_data)
        except ValidationError as exc:
            raise ConfigurationError("Invalid workspace configuration update.", context={"errors": exc.errors(include_input=False)}) from exc
        _validate_target_paths(candidate)
        try:
            _atomic_write(config_path, _workspace_yaml_bytes(candidate))
            _restrict_workspace_config_permissions(config_path)
        except OSError as exc:
            raise ConfigurationError(
                "Unable to update workspace configuration.",
                context={"name": current.name, "platform": platform},
            ) from exc
        return candidate


def workspace_revision(config_path: Path) -> str:
    try:
        return _revision(config_path.read_bytes())
    except OSError as exc:
        raise ConfigurationError("Unable to read workspace configuration.", context={"path": str(config_path)}) from exc


def _revision(source: bytes) -> str:
    return f"sha256:{hashlib.sha256(source).hexdigest()}"


def _workspace_yaml_bytes(config: WorkspaceConfig) -> bytes:
    return yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False).encode("utf-8")


def _validate_target_paths(config: WorkspaceConfig, *, guest_verified_windows_target: bool = False) -> None:
    target = config.target
    path: Path | None = None
    description = "target path"
    if isinstance(target, WebWorkspaceTarget):
        path = target.browser_executable_path
        description = "Web browser executable path"
    elif isinstance(target, WindowsWorkspaceTarget):
        path = target.app_path
        description = "Windows application path"
        if guest_verified_windows_target:
            if not path.is_absolute() or path.suffix.casefold() != ".exe":
                raise ConfigurationError(
                    "A guest Windows application path must identify an absolute .exe path.",
                    context={"path": str(path), "workspace_failure": "configuration_conflict"},
                )
            return
    elif isinstance(target, MacOSWorkspaceTarget) and target.app_path is not None:
        path = target.app_path
        description = "macOS application path"
    elif isinstance(target, IOSWorkspaceTarget) and target.app_path is not None:
        if not target.app_path.expanduser().is_absolute():
            raise ConfigurationError(
                "iOS application path must be an absolute non-symlink .app bundle or .ipa archive.",
                context={"path": str(target.app_path), "workspace_failure": "configuration_conflict"},
            )
        if not target.app_path.expanduser().exists():
            raise ConfigurationError(
                "iOS application path does not exist.",
                context={"path": str(target.app_path.expanduser()), "workspace_failure": "configuration_conflict"},
            )
        if not _is_ios_app_bundle_or_ipa(target.app_path):
            raise ConfigurationError(
                "iOS application path must identify an existing non-symlink .app bundle (with Info.plist) or .ipa archive.",
                context={"path": str(target.app_path), "workspace_failure": "configuration_conflict"},
            )
        return
    if path is None:
        return
    normalized = path.expanduser().resolve()
    if not normalized.exists():
        raise ConfigurationError(f"{description} does not exist.", context={"path": str(normalized), "workspace_failure": "configuration_conflict"})
    if isinstance(target, (WebWorkspaceTarget, WindowsWorkspaceTarget)) and not normalized.is_file():
        raise ConfigurationError(f"{description} must be a file.", context={"path": str(normalized), "workspace_failure": "configuration_conflict"})
    if isinstance(target, MacOSWorkspaceTarget) and not _is_macos_app_bundle_or_executable(normalized):
        raise ConfigurationError(
            "macOS application path must identify an existing app bundle or executable.",
            context={"path": str(normalized), "workspace_failure": "configuration_conflict"},
        )
    if isinstance(target, WebWorkspaceTarget) and not web_executable_matches_channel(target.browser_channel, normalized):
        raise ConfigurationError(
            "Web browser executable path does not match the configured Web preset channel.",
            context={"path": str(normalized), "channel": target.browser_channel, "workspace_failure": "configuration_conflict"},
        )
    if isinstance(target, WebWorkspaceTarget) and os.name != "nt" and not os.access(normalized, os.X_OK):
        raise ConfigurationError(f"{description} must be executable.", context={"path": str(normalized), "workspace_failure": "configuration_conflict"})


def _restrict_workspace_config_permissions(path: Path) -> None:
    if os.name != "nt":
        path.chmod(0o600)


def _ensure_managed_directory(root: Path, directory: Path, created_paths: list[Path]) -> None:
    current = root
    if current.is_symlink() or not current.is_dir():
        raise ConfigurationError("Workspace root is unavailable.", context={"root_path": str(root), "workspace_failure": "identity_unavailable"})
    for part in directory.relative_to(root).parts:
        current /= part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise ConfigurationError("Workspace managed directory is unavailable.", context={"path": str(current), "workspace_failure": "configuration_conflict"})
        if not current.exists():
            current.mkdir()
            created_paths.append(current)


def _rollback_created_paths(paths: list[Path]) -> None:
    for path in reversed(paths):
        try:
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
        except OSError:
            continue
