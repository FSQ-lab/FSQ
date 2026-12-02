# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Stage Windows workspace inputs and publish guest evidence after quiescence."""

import filecmp
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PureWindowsPath

import yaml

from fsq_agent.application import ApplicationError, ApplicationErrorCategory, ApplicationErrorCode
from fsq_agent.case_dsl import FsqCaseLoader, is_fsq_case_file
from fsq_agent.config import PLATFORM_CONFIG_PATHS, find_quick_test_workspace, load_quick_test_workspace_settings
from fsq_agent.models import ConfigurationError

WINDOWS_CONFIG = Path(".fsq/config/config.windows.yaml")
_CASES = Path("cases/windows")
_KNOWLEDGE = Path("knowledge/windows")
_RUNS = Path(".fsq/runs/windows")
_SUITES = Path(".fsq/suites")
_JOURNAL = ".workspace-publication.json"
_PRIVATE_INPUT_DIRECTORIES = {".fsq", ".git"}
_PRIVATE_WORKSPACE_FILES = {"wsb-sandbox.json", _JOURNAL}


@dataclass(frozen=True, slots=True)
class WorkspaceStage:
    ready: bool
    platform_revision: str | None = None


def _redirected(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _mode(path: Path) -> int | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _redirected(info):
        raise OSError("Redirected Windows Sandbox workspace path")
    return info.st_mode


def _directory(path: Path) -> bool:
    for component in (*reversed(path.parents), path):
        mode = _mode(component)
        if mode is None:
            return False
        if not stat.S_ISDIR(mode):
            raise OSError("Invalid Windows Sandbox workspace directory")
    return True


def _file(path: Path) -> bool:
    if not _directory(path.parent):
        return False
    mode = _mode(path)
    if mode is not None and not stat.S_ISREG(mode):
        raise OSError("Invalid Windows Sandbox workspace file")
    return mode is not None


def _validate_tree(root: Path) -> None:
    for path in root.iterdir():
        mode = _mode(path)
        if mode is not None and stat.S_ISDIR(mode):
            _validate_tree(path)
        elif mode is None or not stat.S_ISREG(mode):
            raise OSError("Invalid Windows Sandbox workspace artifact")


def _check_roots(mirror: Path, host: Path) -> None:
    if any(not root.is_absolute() or ".." in root.parts for root in (mirror, host)):
        raise ValueError("Invalid Windows Sandbox workspace roots")
    if mirror.is_relative_to(host) or host.is_relative_to(mirror):
        raise ValueError("Windows Sandbox workspace mirror overlaps its host Workspace")
    _directory(host)
    _directory(mirror)


def _private_input(relative: Path) -> bool:
    return relative.parts[0].casefold() in _PRIVATE_WORKSPACE_FILES or any(part.casefold() in _PRIVATE_INPUT_DIRECTORIES for part in relative.parts)


def _copy_workspace_inputs(host: Path, staging: Path, relative: Path, *, strict: bool = False) -> None:
    source_directory = host / relative
    if not _directory(source_directory):
        return
    (staging / relative).mkdir(parents=True, exist_ok=True)
    for source in source_directory.iterdir():
        child = relative / source.name
        managed_platform_tree = len(child.parts) == 2 and child.parts[0].casefold() in {"cases", "knowledge"} and child.parts[1].casefold() in PLATFORM_CONFIG_PATHS
        if _private_input(child) or managed_platform_tree:
            continue
        info = source.lstat()
        if _redirected(info):
            if strict:
                raise OSError("Redirected Windows Sandbox workspace path")
            continue
        target = staging / child
        if stat.S_ISDIR(info.st_mode):
            _copy_workspace_inputs(host, staging, child, strict=strict)
        elif stat.S_ISREG(info.st_mode):
            shutil.copyfile(source, target)
        elif strict:
            raise OSError("Invalid Windows Sandbox workspace artifact")


def _read_quick_revision(host: Path, user_root: Path, config_exists: bool) -> str | None:
    entry = find_quick_test_workspace(user_root)
    if host != user_root / "quick-test" or (entry is not None and entry.root_path.resolve() != host):
        raise ConfigurationError("Unexpected dedicated Quick Test Workspace root.")
    if entry is None and _directory(host) and any(path.name != "wsb-sandbox.json" or not _file(path) for path in host.iterdir()):
        raise ConfigurationError("The dedicated Quick Test Workspace contains unrelated files.")
    if not config_exists:
        return None
    _, revision, _ = load_quick_test_workspace_settings("windows", None, user_root)
    return revision


def _quick_revision(host: Path, user_root: Path, config_exists: bool) -> str | None:
    try:
        return _read_quick_revision(host, user_root, config_exists)
    except ConfigurationError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.QUICK_TEST_WORKSPACE_CONFLICT,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="The dedicated Quick Test Workspace configuration could not be verified.",
            action="Inspect the dedicated Workspace registration and configuration before retrying.",
            details={"reason": exc.context.get("workspace_failure", "identity_conflict")},
        ) from exc


def stage_workspace(
    mirror: Path,
    host: Path,
    user_root: Path,
    guest: str,
    *,
    quick: bool,
    case_path: Path | None = None,
    app_path_rebases: Sequence[tuple[str, str]] = (),
) -> WorkspaceStage:
    """Populate an empty mirror without changing any input on the host."""
    _check_roots(mirror, host)
    if _directory(mirror) and any(mirror.iterdir()):
        raise OSError("Windows Sandbox workspace mirror is not empty")
    mirror.mkdir(parents=True, exist_ok=True)
    config = host / WINDOWS_CONFIG
    exists = _file(config)
    revision = _quick_revision(host, user_root, exists) if quick else None
    if not exists:
        if quick:
            return WorkspaceStage(False)
        raise FileNotFoundError("Missing Windows Workspace configuration")
    original = config.read_bytes()
    if revision is not None:
        # Do not stage a concurrent edit under the revision of the earlier snapshot.
        if f"sha256:{sha256(original).hexdigest()}" != revision:
            raise OSError("Windows Workspace configuration changed during Sandbox staging")
    raw = yaml.safe_load(original)
    if not isinstance(raw, dict):
        raise TypeError("Windows Workspace configuration must be a YAML mapping")
    raw["root_path"] = guest
    target = raw.get("target")
    if isinstance(target, dict) and isinstance(target.get("app_path"), str):
        executable = PureWindowsPath(target["app_path"])
        for source, destination in app_path_rebases:
            if executable.is_relative_to(PureWindowsPath(source)):
                target["app_path"] = str(PureWindowsPath(destination, executable.relative_to(PureWindowsPath(source))))
                break
    # Build the snapshot in an unshared sibling, not through guest-visible
    # paths. Move the inputs into the fixed mapped root only after preparation.
    with tempfile.TemporaryDirectory(prefix=".workspace-inputs-", dir=mirror.parent) as temporary:
        staging = Path(temporary)
        staged = staging / WINDOWS_CONFIG
        staged.parent.mkdir(parents=True)
        staged.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
        for relative in (_KNOWLEDGE,) if quick else (_CASES, _KNOWLEDGE):
            _copy_workspace_inputs(host, staging, relative, strict=True)
        if not quick:
            # Arbitrary runShell commands can read any ordinary Workspace-relative input.
            _copy_workspace_inputs(host, staging, Path())
        if case_path is not None and case_path.is_relative_to(host) and not case_path.is_relative_to(host / _CASES):
            relative = case_path.relative_to(host)
            if ".." in relative.parts:
                raise ValueError("Windows Sandbox source Case escapes its Workspace")
            if not _file(case_path):
                raise FileNotFoundError("Missing Windows Sandbox source Case")
            staged_case = staging / relative
            if not staged_case.is_file():
                staged_case.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(case_path, staged_case)
        _directory(mirror)
        for item in staging.iterdir():
            item.rename(mirror / item.name)
    return WorkspaceStage(True, revision)


def _replay_hooks(content: bytes, source: Path) -> tuple[str, ...]:
    try:
        case = FsqCaseLoader().load_text(content.decode("utf-8"), source)
    except (ConfigurationError, UnicodeError):
        # Preserve the selected input; the guest reports invalid Case content.
        return ()
    return tuple(action.value for hook in (*case.config.on_case_start, *case.config.on_case_complete) for action in hook.actions if action.action_name == "runCase")


def replay_run_input(relative: Path) -> Path | None:
    if relative.is_relative_to(_RUNS):
        run_input = relative.relative_to(_RUNS)
        if len(run_input.parts) >= 2 and not _private_input(run_input):
            return run_input
    return None


def stage_replay_sources(mirror: Path, host: Path, case_paths: Sequence[Path], *, run_inputs: Path | None = None) -> None:
    """Preserve selected Workspace-relative Cases and their contained runCase inputs."""
    _check_roots(mirror, host)
    if run_inputs is not None:
        _check_roots(run_inputs, host)
    staged: dict[Path, tuple[str, ...]] = {}
    for selected in case_paths:
        relative = selected.relative_to(host)
        run_input = replay_run_input(relative)
        if not relative.parts or ".." in relative.parts or not is_fsq_case_file(selected) or (_private_input(relative) and (run_input is None or run_inputs is None)):
            raise ValueError("Invalid Windows Sandbox replay source Case")
        # Strict replay resolves even nested hooks against the selected Case's
        # parent, not the parent of the dependency declaring the hook.
        root = selected.parent
        seen: set[Path] = set()
        pending = [selected]
        while pending:
            requested = pending.pop()
            source = Path(os.path.normpath(requested))
            if source in seen or not source.is_relative_to(root) or not is_fsq_case_file(source):
                continue
            source_relative = source.relative_to(host)
            if run_input is not None and run_inputs is not None:
                # Never place staged inputs in the workspace's harvest tree.
                child_input = replay_run_input(source_relative)
                if child_input is None:
                    continue
                target = run_inputs / child_input
            else:
                if _private_input(source_relative):
                    continue
                target = mirror / source_relative
            seen.add(source)
            if not _file(requested):
                if source == selected:
                    raise FileNotFoundError("Missing Windows Sandbox replay source Case")
                continue
            if source not in staged:
                content = source.read_bytes()
                _directory(target.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as file:
                    file.write(content)
                staged[source] = _replay_hooks(content, source)
            for hook in staged[source]:
                child = PureWindowsPath(hook.strip())
                if not child.anchor and all(":" not in part and not PureWindowsPath(part).is_reserved() for part in child.parts):
                    pending.append(root.joinpath(*child.parts))


def record_workspace(lease_root: Path, mirror: Path, host: Path) -> None:
    """Persist host-owned recovery intent before starting a guest invocation."""
    relative = mirror.relative_to(lease_root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("Invalid Windows Sandbox workspace journal paths")
    _check_roots(mirror, host)
    fd, name = tempfile.mkstemp(prefix=".workspace-publication-", dir=lease_root)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"mirror": relative.as_posix(), "host": str(host)}, file)
            file.flush()
            os.fsync(file.fileno())
        os.link(temp, lease_root / _JOURNAL)
    finally:
        temp.unlink()


def _same_tree(source: Path, destination: Path) -> bool:
    if not _directory(destination):
        return False
    _validate_tree(destination)
    source_entries = {path.name: path for path in source.iterdir()}
    destination_entries = {path.name: path for path in destination.iterdir()}
    if source_entries.keys() != destination_entries.keys():
        return False
    return all(
        _same_tree(path, destination_entries[name]) if path.is_dir() else destination_entries[name].is_file() and filecmp.cmp(path, destination_entries[name], shallow=False)
        for name, path in source_entries.items()
    )


def _publish_directories(mirror: Path, host: Path, relative: Path) -> None:
    source = mirror / relative
    if not _directory(source):
        return
    destination = host / relative
    _directory(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        mode = _mode(item)
        if mode is None or not stat.S_ISDIR(mode):
            continue
        _validate_tree(item)
        target = destination / item.name
        if _directory(target):
            if _same_tree(item, target):
                continue  # Recovery after a crash following publication.
            raise FileExistsError("A Windows Sandbox artifact identity already exists on the host")
        with tempfile.TemporaryDirectory(prefix=".wsb-publication-", dir=destination) as temporary:
            staged = Path(temporary) / "artifact"
            shutil.copytree(item, staged)
            staged.rename(target)


def clear_workspace_mirror(mirror: Path) -> None:
    """Empty our mapped directory without replacing it or following redirects."""
    if not mirror.is_absolute() or mirror == Path(mirror.anchor) or ".." in mirror.parts:
        raise ValueError("Invalid Windows Sandbox workspace mirror")
    if not _directory(mirror):
        return
    for child in mirror.iterdir():
        info = child.lstat()
        if stat.S_ISDIR(info.st_mode):
            if _redirected(info):
                child.rmdir()  # A Windows junction; remove the link itself.
            else:
                shutil.rmtree(child)
        else:
            child.unlink()


def harvest_workspace(lease_root: Path, *, clear: bool = False) -> None:
    """Publish recoverable artifacts after the invocation or Sandbox has stopped."""
    journal = lease_root / _JOURNAL
    if not _file(journal):
        return
    descriptor = json.loads(journal.read_text(encoding="utf-8"))
    relative = Path(descriptor["mirror"])
    host = Path(descriptor["host"])
    if relative.anchor or not relative.parts or ".." in relative.parts or not host.is_absolute():
        raise ValueError("Invalid Windows Sandbox workspace recovery descriptor")
    mirror = lease_root / relative
    _check_roots(mirror, host)
    for relative in (_RUNS, _SUITES):
        _publish_directories(mirror, host, relative)
    journal.unlink()
    if clear:
        clear_workspace_mirror(mirror)
