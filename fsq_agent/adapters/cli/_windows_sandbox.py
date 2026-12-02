# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import codecs
import contextlib
import ctypes
import json
import os
import re
import shutil
import site
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Literal, NoReturn
from uuid import uuid4
from xml.sax.saxutils import escape as _xml_escape

import yaml

from fsq_agent.application import (
    SANDBOX_BACKEND_PLATFORMS,
    ApplicationError,
    ApplicationErrorCategory,
    ApplicationErrorCode,
    QuickTestSandboxMount,
    QuickTestSandboxSpec,
    SandboxBackend,
    WorkspaceRequest,
    require_initialized_workspace,
)
from fsq_agent.config import (
    inspect_registered_workspace,
    list_workspace_registry,
    load_user_provider_config,
    load_windows_application_catalogue,
    seed_sandbox_quick_test_workspace,
)
from fsq_agent.models import ConfigurationError, WindowsWorkspaceTarget

from ._wsb_case_publication import publish_sandbox_case
from ._wsb_lease import Lease, WsbSlot, _environment_ids, slot_lock, start_managed_slot
from ._wsb_workspace import WINDOWS_CONFIG, clear_workspace_mirror, harvest_workspace, record_workspace, replay_run_input, stage_replay_sources, stage_workspace

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

SandboxCommandKind = Literal["case_create", "case_test", "quick_test_run", "quick_test_replay"]

_GUEST_USER_HOME = r"C:\Users\WDAGUtilityAccount"
_GUEST_USER_FSQ = rf"{_GUEST_USER_HOME}\.fsq"
_GUEST_QUICK_TEST_ROOT = rf"{_GUEST_USER_FSQ}\quick-test"
_GUEST_WORKSPACE_ROOT = rf"{_GUEST_USER_HOME}\fsq-workspace"
_GUEST_OUT_DIR = r"C:\fsq_sandbox"
_GUEST_PY_BASE = r"C:\fsq_pybase"
_GUEST_SITE_PACKAGES = r"C:\fsq_site"
_GUEST_PACKAGE_ROOT = r"C:\fsq_pkg"
_GUEST_HOST_FSQ_SNAPSHOT = r"C:\fsq_user_cfg"
_GUEST_CASE_FILE_DIR = rf"{_GUEST_OUT_DIR}\case_src"
_RUN_CASE_INPUT_DIR = "run_inputs"
_GUEST_RUN_CASE_DIR = rf"{_GUEST_CASE_FILE_DIR}\{_RUN_CASE_INPUT_DIR}"
_GUEST_AUTO_APP_DIR = r"C:\fsq_app"
_GUEST_RECORDED_STAGING_FILE = "recovered_recorded.fsq.yaml"
_SETUP_STDERR_MAX_CHARS = 1200
_SECRET_KEY_VALUE_RE = re.compile(r"(?i)(\b(?:api[_-]?key|token|secret|password|passwd|authorization|bearer)\b\s*[:=]\s*)([^\s,;'\"]+)")

_WSB_CONFIG_XML = "<Configuration><VGpu>Enable</VGpu><Networking>Enable</Networking><MemoryInMB>8192</MemoryInMB></Configuration>"


def sanitize_setup_stderr(stderr_text: str, *, max_chars: int = _SETUP_STDERR_MAX_CHARS) -> str:
    cleaned = _SECRET_KEY_VALUE_RE.sub(r"\1[REDACTED]", stderr_text or "")
    cleaned = "".join(ch if (ord(ch) >= 32 or ch in ("\n", "\t")) and ord(ch) != 127 else " " for ch in cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


def render_wsb_config_xml(mounts: Sequence[QuickTestSandboxMount] = ()) -> str:
    if not mounts:
        return _WSB_CONFIG_XML
    folder_entries: list[str] = []
    for mount in mounts:
        host_str = _xml_escape(str(mount.host))
        guest_str = _xml_escape(mount.guest)
        readonly_str = "true" if mount.readonly else "false"
        folder_entries.append(f"<MappedFolder><HostFolder>{host_str}</HostFolder><SandboxFolder>{guest_str}</SandboxFolder><ReadOnly>{readonly_str}</ReadOnly></MappedFolder>")
    mapped_xml = f"<MappedFolders>{''.join(folder_entries)}</MappedFolders>"
    return f"<Configuration><VGpu>Enable</VGpu><Networking>Enable</Networking><MemoryInMB>8192</MemoryInMB>{mapped_xml}</Configuration>"


def _is_windows_preset_id(raw_app: str) -> bool:
    try:
        catalogue = load_windows_application_catalogue()
    except Exception:  # noqa: BLE001
        return False
    lowered = raw_app.strip().casefold()
    return any(entry.id.casefold() == lowered for entry in catalogue)


def resolve_sandbox_mounts_and_guest_app(
    *,
    app: str | None,
    current_directory: Path,
    sandbox_spec: QuickTestSandboxSpec | None,
) -> tuple[tuple[QuickTestSandboxMount, ...], str | None, list[tuple[str, Path]]]:
    """Resolve effective WSB mounts and guest --app value.

    - Explicit mounts in sandbox_spec are resolved against current_directory and validated as existing directories.
    - When mounts are omitted and app points to a local .exe file, automatically mount its parent directory
      read-only to C:\\fsq_app and rebase guest app to C:\\fsq_app\\<exe_name>.
    - If explicit mounts cover the local .exe file, rebase guest app under that mount's guest folder.
    """
    resolved_mounts: list[QuickTestSandboxMount] = []
    path_rebases: list[tuple[str, Path]] = []
    explicit_mounts = sandbox_spec.mounts if sandbox_spec is not None else []
    for mount in explicit_mounts:
        host_dir = mount.host if mount.host.is_absolute() else (current_directory / mount.host)
        try:
            host_resolved = host_dir.expanduser().resolve()
        except OSError as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.QUICK_TEST_TARGET_NOT_FOUND,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Sandbox mount host directory could not be resolved: {mount.host}",
                action="Provide an existing host directory path for each sandbox.mounts entry.",
            ) from exc
        if not host_resolved.is_dir():
            raise ApplicationError(
                code=ApplicationErrorCode.QUICK_TEST_TARGET_NOT_FOUND,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Sandbox mount host directory does not exist: {mount.host}",
                action="Create the host directory or correct sandbox.mounts[].host.",
            )
        resolved_mounts.append(QuickTestSandboxMount(host=host_resolved, guest=mount.guest, readonly=mount.readonly))
        path_rebases.append((mount.guest, host_resolved))

    guest_app = app
    if app is not None and app.strip():
        stripped = app.strip()
        if not _is_windows_preset_id(stripped):
            candidate = Path(stripped)
            resolved_exe = candidate if candidate.is_absolute() else (current_directory / candidate)
            if resolved_exe.is_file() and resolved_exe.suffix.casefold() == ".exe":
                exe_resolved = resolved_exe.resolve()
                matched_mount: QuickTestSandboxMount | None = None
                for mount in resolved_mounts:
                    if _is_subpath(exe_resolved, mount.host):
                        matched_mount = mount
                        break
                if matched_mount is not None:
                    rel = exe_resolved.relative_to(matched_mount.host)
                    guest_app = str(PureWindowsPath(matched_mount.guest) / PureWindowsPath(*rel.parts))
                elif not resolved_mounts:
                    auto_mount = QuickTestSandboxMount(host=exe_resolved.parent, guest=_GUEST_AUTO_APP_DIR, readonly=True)
                    resolved_mounts.append(auto_mount)
                    path_rebases.append((_GUEST_AUTO_APP_DIR, exe_resolved.parent))
                    guest_app = str(PureWindowsPath(_GUEST_AUTO_APP_DIR) / exe_resolved.name)

    return tuple(resolved_mounts), guest_app, path_rebases


_REQUIRED_VC_RUNTIME_DLLS = (
    "mfc140u.dll",
    "msvcp140.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
)
_OPTIONAL_VC_RUNTIME_DLLS = (
    "msvcp140_1.dll",
    "msvcp140_2.dll",
    "concrt140.dll",
    "vccorlib140.dll",
)
_SANDBOX_CLIENT_PROCESS_NAMES = ("WindowsSandboxClient.exe", "WindowsSandboxRemoteSession.exe")
_HWND_BOTTOM = 1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_WINDOWS_STATUS_NAMES: dict[int, str] = {
    0x80004005: "E_FAIL",
    0x80070002: "ERROR_FILE_NOT_FOUND",
    0x80070005: "E_ACCESSDENIED",
    0x80070057: "E_INVALIDARG",
    0x800704C7: "ERROR_CANCELLED",
    0x80370102: "HCS_E_HYPERV_NOT_INSTALLED",
    0x80370109: "HCS_E_SERVICE_NOT_AVAILABLE",
    0x8037010D: "HCS_E_TERMINATED",
    0x8037010E: "HCS_E_SYSTEM_NOT_FOUND",
    0x80370114: "HCS_E_OPERATION_TIMEOUT",
    0xC0000005: "STATUS_ACCESS_VIOLATION",
    0xC000001D: "STATUS_ILLEGAL_INSTRUCTION",
    0xC000007B: "STATUS_INVALID_IMAGE_FORMAT",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC0000135: "STATUS_DLL_NOT_FOUND",
    0xC0000139: "STATUS_ENTRYPOINT_NOT_FOUND",
    0xC000013A: "STATUS_CONTROL_C_EXIT",
    0xC0000142: "STATUS_DLL_INIT_FAILED",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN",
}


def describe_windows_exit_code(exit_code: int) -> dict[str, str]:
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return {}
    if exit_code >= 0 and exit_code < 0x80000000:
        return {}
    unsigned = exit_code & 0xFFFFFFFF
    info: dict[str, str] = {"hex": f"0x{unsigned:08X}"}
    known = _WINDOWS_STATUS_NAMES.get(unsigned)
    if known is not None:
        info["name"] = known
    return info


def _exit_code_details(prefix: str, exit_code: int) -> dict[str, object]:
    details: dict[str, object] = {f"{prefix}_exit_code": exit_code}
    described = describe_windows_exit_code(exit_code)
    if "hex" in described:
        details[f"{prefix}_exit_code_hex"] = described["hex"]
    if "name" in described:
        details[f"{prefix}_exit_code_name"] = described["name"]
    return details


def _guest_site_mount_path(index: int) -> str:
    return _GUEST_SITE_PACKAGES if index == 0 else rf"{_GUEST_SITE_PACKAGES}_{index}"


def _normalize_site_packages_dirs(site_packages: Path | Sequence[Path] | None) -> tuple[Path, ...]:
    if site_packages is None:
        return ()
    if isinstance(site_packages, Path):
        return (site_packages,)
    return tuple(site_packages)


def _render_sitecustomize_source(*, guest_site_dirs: Sequence[str] = (_GUEST_SITE_PACKAGES,), guest_workspace_root: str = _GUEST_WORKSPACE_ROOT) -> str:
    guest_vc_dlls = rf"{_GUEST_OUT_DIR}\vc_dlls"
    site_dirs_tuple = tuple(guest_site_dirs) if guest_site_dirs else (_GUEST_SITE_PACKAGES,)
    dll_dirs: list[str] = [guest_vc_dlls]
    for guest_site in site_dirs_tuple:
        dll_dirs.extend([rf"{guest_site}\pywin32_system32", rf"{guest_site}\Pythonwin"])
    dll_dirs.append(_GUEST_PY_BASE)
    return f"""# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import os
import pathlib
import site
import sys

if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 0

for _site_dir in {site_dirs_tuple!r}:
    if os.path.isdir(_site_dir):
        site.addsitedir(_site_dir)

_SANDBOX_DLL_DIRS = {tuple(dll_dirs)!r}
_SANDBOX_DLL_HANDLES = []
if hasattr(os, "add_dll_directory"):
    for _dll_dir in _SANDBOX_DLL_DIRS:
        if os.path.isdir(_dll_dir):
            try:
                _SANDBOX_DLL_HANDLES.append(os.add_dll_directory(_dll_dir))
            except OSError:
                pass
_SANDBOX_MOUNT_CANONICAL = {{
    os.path.normcase({guest_workspace_root!r}): {guest_workspace_root!r},
    os.path.normcase({_GUEST_QUICK_TEST_ROOT!r}): {_GUEST_QUICK_TEST_ROOT!r},
}}
_orig_is_symlink = pathlib.Path.is_symlink
_orig_resolve = pathlib.Path.resolve


def _sandbox_is_symlink(self: pathlib.Path) -> bool:
    try:
        normalized = os.path.normcase(os.path.abspath(os.fspath(self)))
    except Exception:
        return _orig_is_symlink(self)
    if normalized in _SANDBOX_MOUNT_CANONICAL:
        return False
    return _orig_is_symlink(self)


def _sandbox_resolve(self: pathlib.Path, strict: bool = False) -> pathlib.Path:
    try:
        abs_str = os.path.abspath(os.fspath(self))
        norm_str = os.path.normcase(abs_str)
        for norm_root, canonical_root in _SANDBOX_MOUNT_CANONICAL.items():
            if norm_str == norm_root:
                if strict and not os.path.exists(abs_str):
                    raise FileNotFoundError(abs_str)
                return pathlib.Path(canonical_root)
            prefix = norm_root + "\\\\"
            if norm_str.startswith(prefix):
                rel = os.path.relpath(abs_str, canonical_root)
                if rel != ".." and not rel.startswith("..\\\\"):
                    candidate = canonical_root if rel == "." else canonical_root + "\\\\" + rel
                    if strict and not os.path.exists(candidate):
                        raise FileNotFoundError(candidate)
                    return pathlib.Path(candidate)
    except FileNotFoundError:
        raise
    except Exception:
        pass
    return _orig_resolve(self, strict=strict)


pathlib.Path.is_symlink = _sandbox_is_symlink  # type: ignore[method-assign]
pathlib.Path.resolve = _sandbox_resolve  # type: ignore[method-assign]

try:
    import comtypes.client
    import comtypes.gen
except Exception:
    comtypes = None
else:
    _cache_dir = pathlib.Path(os.environ.get("TEMP", r"C:\\Temp")) / "comtypes_cache"
    _cache_dir.mkdir(parents=True, exist_ok=True)
    comtypes.client.gen_dir = str(_cache_dir)

    if str(_cache_dir) not in comtypes.gen.__path__:
        comtypes.gen.__path__.insert(0, str(_cache_dir))
"""


def _render_guest_bootstrap_source(*, guest_out_dir: str = _GUEST_OUT_DIR, guest_snapshot: str = _GUEST_HOST_FSQ_SNAPSHOT) -> str:
    return f"""# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import pathlib
import shutil
import subprocess
import sys
from contextlib import nullcontext
from runpy import run_path

OUT_DIR = pathlib.Path({guest_out_dir!r})
SNAPSHOT_FSQ = pathlib.Path({guest_snapshot!r})
GUEST_FSQ = pathlib.Path.home() / ".fsq"


def _sync_user_config() -> None:
    GUEST_FSQ.mkdir(parents=True, exist_ok=True)
    cfg = SNAPSHOT_FSQ / "config.yaml"
    if cfg.is_file():
        shutil.copy2(cfg, GUEST_FSQ / "config.yaml")
    src_auth = SNAPSHOT_FSQ / "auth"
    if src_auth.is_dir():
        dst_auth = GUEST_FSQ / "auth"
        dst_auth.mkdir(parents=True, exist_ok=True)
        for item in src_auth.iterdir():
            if item.is_file():
                shutil.copy2(item, dst_auth / item.name)


def main() -> int:
    spec = json.loads((OUT_DIR / "command.json").read_text(encoding="utf-8"))
    reused = spec.get("sandbox_reused")
    job_script = SNAPSHOT_FSQ.parent / "_run_job.py"
    helpers = run_path(str(job_script)) if reused is True else {{}}
    cancel_file = OUT_DIR / "cancel.marker"
    if reused is None:
        cmd = [sys.executable, "-m", "fsq_agent.cli", *spec["cli_args"]]
    else:
        entry = (
            "from fsq_agent.execution import sandbox_run_provenance\\n"
            "from fsq_agent.adapters.cli import main\\n"
        )
        if reused is True:
            entry += (
                "from runpy import run_path\\n"
                "from pathlib import Path\\n"
                "from fsq_agent.adapters.cli._main import _DEFER_CASE_PUBLICATION\\n"
                "_DEFER_CASE_PUBLICATION.set(True)\\n"
                "run_path(" + repr(str(job_script)) + ")['watch_guest_cancellation'](Path(" + repr(str(cancel_file)) + "))\\n"
            )
        entry += "with sandbox_run_provenance(" + repr(reused) + "): main()"
        cmd = [sys.executable, "-c", entry, *spec["cli_args"]]
    stdout_path = OUT_DIR / "guest_stdout.jsonl"
    stderr_path = OUT_DIR / "guest_stderr.log"
    config_scope = helpers["isolated_guest_user_config"](GUEST_FSQ) if reused is True else nullcontext()
    with config_scope:
        _sync_user_config()
        with stdout_path.open("w", encoding="utf-8", buffering=1) as out_stream, stderr_path.open("w", encoding="utf-8", buffering=1) as err_stream:
            if reused is True:
                rc = helpers["run_guest_command"](cmd, cwd=spec["cwd"], stdout=out_stream, stderr=err_stream, cancel_file=cancel_file)
            else:
                proc = subprocess.Popen(cmd, cwd=spec["cwd"], stdout=out_stream, stderr=err_stream, text=True, encoding="utf-8")
                rc = proc.wait()
    if reused is True:
        (OUT_DIR / "cleanup.marker").touch()
    (OUT_DIR / "exit_code.txt").write_text(str(rc), encoding="utf-8")
    (OUT_DIR / "done.marker").write_text("done\\n", encoding="utf-8")
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        (OUT_DIR / "bootstrap_error.txt").write_text(f"{{type(exc).__name__}}: {{exc}}\\n", encoding="utf-8")
        (OUT_DIR / "exit_code.txt").write_text("5", encoding="utf-8")
        (OUT_DIR / "done.marker").write_text("error\\n", encoding="utf-8")
        raise
"""


@dataclass(frozen=True)
class SandboxCommandSpec:
    kind: SandboxCommandKind
    current_directory: Path
    output_format: str
    non_interactive: bool
    goal: str | None = None
    app: str | None = None
    app_source: Literal["cli", "project_config"] | None = None
    target_id: str | None = None
    url: str | None = None
    launch_args: tuple[str, ...] = ()
    window_title_re: str | None = None
    case_name: str | None = None
    case_path: Path | None = None
    case_paths: tuple[Path, ...] = ()
    fail_fast: bool = False
    junit_xml_path: Path | None = None
    markdown_summary_path: Path | None = None
    suggest: bool = False
    save_case: str | bool | None = None
    sandbox_spec: QuickTestSandboxSpec | None = None
    user_config_root: Path | None = None
    cli_wsb: bool = False


@dataclass(frozen=True)
class SandboxExecutionOutcome:
    exit_code: int
    terminal_record: dict[str, object] | None
    stderr_text: str
    recovered_candidate_bytes: bytes | None = None


def ensure_sandbox_platform_supported(*, sandbox: SandboxBackend | None, platform: str, udid: str | None = None) -> None:
    if sandbox is None:
        return
    expected_platform = SANDBOX_BACKEND_PLATFORMS[sandbox]
    if platform != expected_platform:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=f"--sandbox {sandbox} is supported only with --platform {expected_platform}.",
            action=f"Omit --sandbox {sandbox} or select --platform {expected_platform}.",
        )
    if udid is not None:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="--udid is supported only with --platform ios.",
            action="Omit --udid or select --platform ios.",
        )


def execute_in_windows_sandbox(
    spec: SandboxCommandSpec,
    *,
    event_callback: Callable[[dict[str, object]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    timeout_seconds: float = 1800.0,
) -> SandboxExecutionOutcome:
    wsb_executable = _require_wsb_executable()
    host_user_root = (spec.user_config_root or Path.home() / ".fsq").expanduser().absolute()
    with slot_lock():
        if cancel_check is not None and cancel_check():
            return SandboxExecutionOutcome(130, None, "")
        return _execute_in_locked_sandbox(spec, wsb_executable, host_user_root, event_callback=event_callback, cancel_check=cancel_check, timeout_seconds=timeout_seconds)


def _execute_in_locked_sandbox(
    spec: SandboxCommandSpec,
    wsb_executable: Path,
    host_user_root: Path,
    *,
    event_callback: Callable[[dict[str, object]], None] | None,
    cancel_check: Callable[[], bool] | None,
    timeout_seconds: float,
) -> SandboxExecutionOutcome:
    if spec.kind in {"case_create", "case_test"}:
        workspace, workspace_name = _resolve_initialized_host_workspace(spec.current_directory, spec.user_config_root)
        host_mount_root = workspace
        guest_mount_root = _GUEST_WORKSPACE_ROOT
    else:
        host_mount_root, _ = _prepare_quick_test_host_root(host_user_root)
        workspace_name = "quick-test"
        guest_mount_root = _GUEST_QUICK_TEST_ROOT
        host_mount_root.mkdir(parents=True, exist_ok=True)
    lease_file = host_user_root / "quick-test" / "wsb-sandbox.json"
    if _is_subpath(host_user_root, host_mount_root) or (spec.kind in {"case_create", "case_test"} and _is_subpath(lease_file, host_mount_root)):
        raise _sandbox_unavailable("The Workspace contains private host FSQ state.", "Use a separate Workspace or the standalone `fsq quick-test run` command.")

    slot = _wsb_slot(host_user_root, wsb_executable) if spec.cli_wsb else None
    if slot is None:
        _ensure_no_running_sandboxes(wsb_executable)
    elif spec.kind == "quick_test_replay":
        slot.reconcile()
        _ensure_no_running_sandboxes(wsb_executable)

    resolved_mounts, guest_app, mount_rebases = resolve_sandbox_mounts_and_guest_app(
        app=spec.app,
        current_directory=spec.current_directory,
        sandbox_spec=spec.sandbox_spec,
    )
    if slot is None or spec.kind == "quick_test_replay":
        _wsb_slot(host_user_root, wsb_executable).validate_mounts(resolved_mounts)
    if slot is not None and spec.kind != "quick_test_replay":
        automatic_app_mount = bool(resolved_mounts) and (spec.sandbox_spec is None or not spec.sandbox_spec.mounts)
        lease = slot.acquire(mounts=resolved_mounts, setup=spec.sandbox_spec, prefer_existing_app_mount=automatic_app_mount)
        if lease is not None:
            if automatic_app_mount and guest_app is not None:
                parent = resolved_mounts[0].host
                selected = next(mount for mount in lease.mounts if mount.readonly and parent.is_relative_to(mount.host))
                relative = parent.relative_to(selected.host)
                guest_app = str(PureWindowsPath(selected.guest, *relative.parts, PureWindowsPath(guest_app).name))
            return _execute_attached(
                spec,
                wsb_executable,
                slot,
                lease,
                host_user_root=host_user_root,
                host_mount_root=host_mount_root,
                workspace_name=workspace_name,
                guest_app=guest_app,
                event_callback=event_callback,
                cancel_check=cancel_check,
                timeout_seconds=timeout_seconds,
            )
    python_base, site_packages_dirs, package_root = _discover_python_mounts()
    external_case_files, guest_cli_args = _build_guest_cli_args(
        spec,
        host_mount_root=host_mount_root,
        guest_mount_root=guest_mount_root,
        guest_app=guest_app,
    )
    path_rebases: list[tuple[str, Path]] = [(guest_mount_root, host_mount_root), *mount_rebases]
    if spec.kind == "quick_test_replay":
        path_rebases.append((_GUEST_RUN_CASE_DIR, host_mount_root / ".fsq" / "runs" / "windows"))
    for guest_case_path, host_case_path in external_case_files:
        path_rebases.append((guest_case_path, host_case_path))

    win_cfg_path = host_mount_root / ".fsq" / "config" / "config.windows.yaml"
    legacy = spec.kind in {"case_create", "case_test"}
    original_win_cfg_bytes = win_cfg_path.read_bytes() if legacy and win_cfg_path.is_file() else None
    rewrote_host_win_cfg = False

    sandbox_id: str | None = None
    connect_proc: subprocess.Popen[bytes] | None = None
    exec_proc: subprocess.Popen[bytes] | None = None

    staging_root = Path(tempfile.mkdtemp(prefix="fsq-wsb-")).resolve()
    staging_dir = staging_root / "control"
    snapshot_fsq_dir = staging_root / "user_cfg"
    mirror = staging_root / "workspace" if not legacy else None
    workspace_recorded = False
    platform_revision: str | None = None
    terminal_record: dict[str, object] | None = None
    restore_error: ApplicationError | None = None
    active_exception: BaseException | None = None
    recovered_candidate_bytes: bytes | None = None
    try:
        include_workspace_entry = legacy
        if mirror is not None:
            mirror.mkdir()
            if spec.kind == "quick_test_run":
                staged = stage_workspace(mirror, host_mount_root, host_user_root, guest_mount_root, quick=True)
                include_workspace_entry = staged.ready
                platform_revision = staged.platform_revision
            elif spec.kind == "quick_test_replay":
                sources = spec.case_paths or ((spec.case_path,) if spec.case_path is not None else ())
                contained = [
                    source
                    for path in sources
                    if (source := _resolve_host_case_path_for_sandbox(path, workspace_root=host_mount_root, current_directory=spec.current_directory)) is not None
                    and source.is_relative_to(host_mount_root)
                ]
                stage_replay_sources(mirror, host_mount_root, contained, run_inputs=staging_dir / "case_src" / _RUN_CASE_INPUT_DIR)
            record_workspace(staging_root, mirror, host_mount_root)
            workspace_recorded = True
        _prepare_guest_user_config_snapshot(
            host_user_root=host_user_root,
            snapshot_dir=snapshot_fsq_dir,
            workspace_name=workspace_name,
            guest_mount_root=guest_mount_root,
            include_workspace_entry=include_workspace_entry,
        )
        _stage_sandbox_files(
            staging_dir=staging_dir,
            guest_cwd=guest_mount_root if spec.kind not in {"quick_test_run", "quick_test_replay"} else _GUEST_OUT_DIR,
            guest_cli_args=guest_cli_args,
            include_package_root=package_root is not None,
            python_base=python_base,
            site_packages=site_packages_dirs,
            external_case_files=external_case_files,
            sandbox_reused=False if spec.cli_wsb else None,
        )
        if spec.sandbox_spec is not None and spec.sandbox_spec.setup:
            _write_sandbox_setup_scripts(staging_dir, spec.sandbox_spec.setup)
        _stage_guest_target_spec(spec, staging_dir)
        if original_win_cfg_bytes is not None:
            _rewrite_workspace_config_root_path(win_cfg_path, guest_mount_root)
            rewrote_host_win_cfg = True

        sandbox_id = _start_sandbox_instance(wsb_executable, mounts=resolved_mounts)
        _share_sandbox_folders(
            wsb_executable,
            sandbox_id=sandbox_id,
            staging_dir=staging_dir,
            python_base=python_base,
            site_packages=site_packages_dirs,
            package_root=package_root,
            snapshot_fsq_dir=snapshot_fsq_dir,
            host_mount_root=mirror if mirror is not None else host_mount_root,
            guest_mount_root=guest_mount_root,
        )

        connect_proc = _connect_and_background_sandbox_window(wsb_executable, sandbox_id=sandbox_id)
        _wait_for_existing_login_session(wsb_executable, sandbox_id=sandbox_id)
        _run_wsb_command(wsb_executable, ["exec", "--id", sandbox_id, "-r", "System", "-c", rf"{_GUEST_OUT_DIR}\_setup.cmd", "--raw"], timeout=30.0)

        if spec.sandbox_spec is not None and spec.sandbox_spec.setup:
            _run_sandbox_setup_commands(
                wsb_executable,
                sandbox_id=sandbox_id,
                commands=spec.sandbox_spec.setup,
                timeout_seconds=spec.sandbox_spec.setup_timeout_seconds,
                staging_dir=staging_dir,
            )

        exec_proc = subprocess.Popen(  # noqa: S603
            [
                str(wsb_executable),
                "exec",
                "--id",
                sandbox_id,
                "-r",
                "ExistingLogin",
                "-d",
                _GUEST_OUT_DIR,
                "-c",
                rf"{_GUEST_OUT_DIR}\_user_run.cmd",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        exit_code, terminal_record, stderr_text = _stream_and_collect_guest_result(
            staging_dir=staging_dir,
            exec_proc=exec_proc,
            host_mount_root=host_mount_root,
            guest_mount_root=guest_mount_root,
            extra_path_rebases=path_rebases[1:],
            event_callback=event_callback,
            cancel_check=cancel_check,
            timeout_seconds=timeout_seconds,
        )
        if spec.kind == "quick_test_replay" and isinstance(terminal_record, dict) and isinstance(terminal_record.get("result"), dict):
            result_payload = terminal_record["result"]
            if spec.app_source == "project_config":
                if isinstance(result_payload.get("resolved_target"), dict) and result_payload["resolved_target"].get("source") == "cli":
                    result_payload["resolved_target"]["source"] = "project_config"
                if isinstance(result_payload.get("cases"), list):
                    for item in result_payload["cases"]:
                        if isinstance(item, dict) and isinstance(item.get("resolved_target"), dict) and item["resolved_target"].get("source") == "cli":
                            item["resolved_target"]["source"] = "project_config"
            if spec.junit_xml_path is not None:
                staged_junit = staging_dir / "_suite_junit.xml"
                if staged_junit.is_file():
                    dest = spec.junit_xml_path if spec.junit_xml_path.is_absolute() else (spec.current_directory / spec.junit_xml_path)
                    dest = dest.resolve()
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    _copy_rebased_text_artifact(staged_junit, dest, path_rebases=path_rebases, xml_escape=True)
                    result_payload["junit_xml_path"] = str(dest)
            if spec.markdown_summary_path is not None:
                staged_md = staging_dir / "_suite_summary.md"
                if staged_md.is_file():
                    dest = spec.markdown_summary_path if spec.markdown_summary_path.is_absolute() else (spec.current_directory / spec.markdown_summary_path)
                    dest = dest.resolve()
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    _copy_rebased_text_artifact(staged_md, dest, path_rebases=path_rebases, xml_escape=False)
                    result_payload["markdown_summary_path"] = str(dest)
    except BaseException as exc:
        active_exception = exc
        raise
    finally:
        _terminate_process_safely(exec_proc)
        _terminate_process_safely(connect_proc)
        try:
            if sandbox_id is not None:
                _stop_sandbox_instance(wsb_executable, sandbox_id)
        finally:
            _cleanup_staging_dir_best_effort(snapshot_fsq_dir)
            if rewrote_host_win_cfg:
                try:
                    _restore_host_workspace_config(win_cfg_path=win_cfg_path, original_bytes=original_win_cfg_bytes, host_mount_root=host_mount_root)
                except ApplicationError as err:
                    restore_error = err
        try:
            if mirror is not None and workspace_recorded:
                try:
                    if spec.kind == "quick_test_run":
                        revision = platform_revision or _publish_quick_workspace_config(mirror, host_user_root, mount_rebases)
                        _restore_platform_revision(terminal_record, revision)
                finally:
                    harvest_workspace(staging_root)
                if spec.kind == "quick_test_run" and spec.save_case not in (None, False):
                    recovered_candidate_bytes = _recover_sandbox_recorded_case_bytes(
                        staging_dir=staging_dir,
                        terminal_record=terminal_record,
                        mounts=resolved_mounts,
                    )
        except ApplicationError as err:
            restore_error = err
        else:
            _cleanup_staging_dir_best_effort(staging_root)
    if restore_error is not None and active_exception is None:
        raise restore_error

    return SandboxExecutionOutcome(
        exit_code=exit_code,
        terminal_record=terminal_record,
        stderr_text=stderr_text,
        recovered_candidate_bytes=recovered_candidate_bytes,
    )


def _require_wsb_executable() -> Path:
    if sys.platform != "win32":
        raise _sandbox_unavailable(
            "Windows Sandbox execution requires a Windows host.",
            "Run Windows Sandbox on an unlocked Windows 11 host with Windows Sandbox enabled.",
        )
    return _resolve_wsb_executable()


def _wsb_slot(user_root: Path, wsb_executable: Path) -> WsbSlot:
    return WsbSlot(user_root, wsb_executable, partial(_run_wsb_command, wsb_executable), recover=_recover_attached_workspace)


def _recover_attached_workspace(lease: Lease) -> None:
    snapshots = lease.staging_dir / "snapshots"
    _safe_wsb_directory(snapshots)
    _cleanup_staging_dir_best_effort(snapshots)
    harvest_workspace(lease.staging_dir)


def start_managed_windows_sandbox(*, current_directory: Path, app: str | None, sandbox_spec: QuickTestSandboxSpec, ttl_seconds: int, reset: bool) -> dict[str, object]:
    wsb_executable = _require_wsb_executable()
    mounts, _, _ = resolve_sandbox_mounts_and_guest_app(app=app, current_directory=current_directory, sandbox_spec=sandbox_spec)
    return start_managed_slot(Path.home() / ".fsq", wsb_executable, mounts=mounts, setup=sandbox_spec, ttl_seconds=ttl_seconds, reset=reset)


def _launch_with_mounts(wsb_executable: Path, mounts: Sequence[QuickTestSandboxMount]) -> str:
    return _start_sandbox_instance(wsb_executable, mounts=mounts)


def mount_managed_windows_sandbox(*, current_directory: Path, mount: QuickTestSandboxMount) -> dict[str, object]:
    wsb_executable = _require_wsb_executable()
    mounts, _, _ = resolve_sandbox_mounts_and_guest_app(app=None, current_directory=current_directory, sandbox_spec=QuickTestSandboxSpec(mounts=[mount]))
    with slot_lock():
        return _wsb_slot(Path.home() / ".fsq", wsb_executable).mount(mounts[0])


def status_managed_windows_sandbox() -> dict[str, object]:
    wsb_executable = _require_wsb_executable()
    with slot_lock():
        return _wsb_slot(Path.home() / ".fsq", wsb_executable).status()


def stop_managed_windows_sandbox() -> dict[str, object]:
    wsb_executable = _require_wsb_executable()
    with slot_lock():
        return _wsb_slot(Path.home() / ".fsq", wsb_executable).stop()


def reconcile_managed_windows_sandbox() -> str | None:
    user_root = Path.home() / ".fsq"
    if sys.platform != "win32" or not (user_root / "quick-test" / "wsb-sandbox.json").exists():
        return None
    try:
        with slot_lock():
            status = _wsb_slot(user_root, _require_wsb_executable()).reconcile()
    except ApplicationError:
        status = None
    if status is None or status.state == "stale":
        return "FSQ-managed Sandbox state could not be reconciled; check `fsq sandbox status` after restoring WSB availability."
    return None


def _runtime_signature(runtime: tuple[Path, tuple[Path, ...], Path | None]) -> bytes:
    base, sites, package = runtime
    return json.dumps([str(base), [str(path) for path in sites], str(package) if package else None]).encode("utf-8")


def _ensure_warm_runtime(lease: Lease, runtime: tuple[Path, tuple[Path, ...], Path | None]) -> None:
    try:
        matched = (lease.staging_dir / "runtime.json").read_bytes() == _runtime_signature(runtime)
    except OSError:
        matched = False
    if not matched:
        raise _sandbox_unavailable("The running Sandbox uses a different or unavailable FSQ runtime.", "Rebuild it with `fsq sandbox start --backend wsb --reset`.")


def _prepare_warm_sandbox(wsb_executable: Path, spec: QuickTestSandboxSpec, lease: Lease) -> None:
    runtime = _discover_python_mounts()
    python_base, site_dirs, package_root = runtime
    control = lease.staging_dir / "control"
    snapshots = lease.staging_dir / "snapshots"
    quick_workspace = lease.staging_dir / "quick-workspace"
    case_workspace = lease.staging_dir / "case-workspace"
    for folder in (control / "runs", snapshots, quick_workspace, case_workspace):
        folder.mkdir(parents=True)
    _stage_sandbox_runtime(control, python_base, site_dirs)
    # Load the process-tree supervisor without importing the FSQ CLI in both guest processes.
    shutil.copyfile(Path(__file__).with_name("_wsb_guest.py"), snapshots / "_run_job.py")
    _share_sandbox_folders(
        wsb_executable,
        sandbox_id=lease.wsb_id,
        staging_dir=control,
        python_base=python_base,
        site_packages=site_dirs,
        package_root=package_root,
        snapshot_fsq_dir=snapshots,
        host_mount_root=quick_workspace,
        guest_mount_root=_GUEST_QUICK_TEST_ROOT,
    )
    _share_wsb_folder(wsb_executable, lease.wsb_id, case_workspace, _GUEST_WORKSPACE_ROOT, writable=True)
    connect_proc = _connect_and_background_sandbox_window(wsb_executable, sandbox_id=lease.wsb_id)
    try:
        _wait_for_existing_login_session(wsb_executable, sandbox_id=lease.wsb_id)
        _run_wsb_command(wsb_executable, ["exec", "--id", lease.wsb_id, "-r", "System", "-c", rf"{_GUEST_OUT_DIR}\_setup.cmd", "--raw"], timeout=30.0)
        if spec.setup:
            _run_sandbox_setup_commands(wsb_executable, sandbox_id=lease.wsb_id, commands=spec.setup, timeout_seconds=spec.setup_timeout_seconds, staging_dir=control)
        (lease.staging_dir / "runtime.json").write_bytes(_runtime_signature(runtime))
    except BaseException:
        _terminate_process_safely(connect_proc)
        raise
    finally:
        for setup_file in control.glob("_setup*"):
            setup_file.unlink()


def _stage_guest_target_spec(spec: SandboxCommandSpec, staging_dir: Path) -> None:
    if spec.kind not in {"quick_test_run", "quick_test_replay"} or not (spec.launch_args or spec.window_title_re is not None):
        return
    target: dict[str, object] = {}
    if spec.launch_args:
        target["launch_args"] = list(spec.launch_args)
    if spec.window_title_re is not None:
        target["window_title_re"] = spec.window_title_re
    (staging_dir / "_guest_spec.json").write_text(json.dumps({"target": target}, ensure_ascii=False), encoding="utf-8")


def _execute_attached(
    spec: SandboxCommandSpec,
    wsb_executable: Path,
    slot: WsbSlot,
    lease: Lease,
    *,
    host_user_root: Path,
    host_mount_root: Path,
    workspace_name: str,
    guest_app: str | None,
    event_callback: Callable[[dict[str, object]], None] | None,
    cancel_check: Callable[[], bool] | None,
    timeout_seconds: float,
) -> SandboxExecutionOutcome:
    run_seq = uuid4().hex
    staging_dir = lease.staging_dir / "control" / "runs" / run_seq
    snapshot = lease.staging_dir / "snapshots" / run_seq
    guest_out_dir = rf"{_GUEST_OUT_DIR}\runs\{run_seq}"
    quick = spec.kind == "quick_test_run"
    guest_workspace = _GUEST_QUICK_TEST_ROOT if quick else _GUEST_WORKSPACE_ROOT
    mirror = lease.staging_dir / ("quick-workspace" if quick else "case-workspace")
    workspace_staging = False
    workspace_recorded = False
    platform_revision: str | None = None
    exec_proc: subprocess.Popen[bytes] | None = None
    exit_code = 5
    status_result: dict[str, object] | None = None
    last_run_id: str | None = None
    healthy = True
    rebases = [(mount.guest, mount.host) for mount in lease.mounts]
    try:
        runtime = _discover_python_mounts()
        _ensure_warm_runtime(lease, runtime)
        python_base, site_dirs, package_root = runtime
        staging_dir.mkdir()
        if _is_subpath(lease.staging_dir, host_mount_root) or _is_subpath(host_mount_root, lease.staging_dir):
            raise _sandbox_unavailable("The Workspace overlaps private host Sandbox staging.", "Use a separate Workspace outside the managed Sandbox state.")
        selected_case = _resolve_host_case_path_for_sandbox(spec.case_path, workspace_root=host_mount_root, current_directory=spec.current_directory) if spec.case_path is not None else None
        workspace_staging = True
        staged = stage_workspace(
            mirror,
            host_mount_root,
            host_user_root,
            guest_workspace,
            quick=quick,
            case_path=selected_case,
            app_path_rebases=[(str(mount.host), mount.guest) for mount in lease.mounts],
        )
        platform_revision = staged.platform_revision
        healthy = False  # The journal must be durable before this mirror can be reused.
        record_workspace(lease.staging_dir, mirror, host_mount_root)
        healthy = True
        workspace_recorded = True
        _prepare_guest_user_config_snapshot(
            host_user_root=host_user_root,
            snapshot_dir=snapshot,
            workspace_name=workspace_name,
            guest_mount_root=guest_workspace,
            include_workspace_entry=staged.ready,
        )
        external_cases, cli_args = _build_guest_cli_args(spec, host_mount_root=host_mount_root, guest_mount_root=guest_workspace, guest_app=guest_app)
        external_cases = [(path.replace(_GUEST_OUT_DIR, guest_out_dir, 1), host) for path, host in external_cases]
        cli_args = [arg.replace(_GUEST_OUT_DIR, guest_out_dir, 1) if arg.startswith(_GUEST_OUT_DIR + "\\") else arg for arg in cli_args]
        _stage_sandbox_files(
            staging_dir=staging_dir,
            guest_cwd=_GUEST_OUT_DIR if quick else guest_workspace,
            guest_cli_args=cli_args,
            include_package_root=package_root is not None,
            python_base=python_base,
            site_packages=site_dirs,
            external_case_files=external_cases,
            guest_out_dir=guest_out_dir,
            guest_snapshot=rf"{_GUEST_HOST_FSQ_SNAPSHOT}\{run_seq}",
            guest_workspace_root=guest_workspace,
            sandbox_reused=True,
        )
        _stage_guest_target_spec(spec, staging_dir)
        exec_proc = subprocess.Popen(  # noqa: S603
            [str(wsb_executable), "exec", "--id", lease.wsb_id, "-r", "ExistingLogin", "-d", r"C:\Windows", "-c", rf"cmd.exe /d /c {guest_out_dir}\_user_run.cmd"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        exit_code, status_result, stderr_text = _stream_and_collect_guest_result(
            staging_dir=staging_dir,
            exec_proc=exec_proc,
            host_mount_root=host_mount_root,
            guest_mount_root=guest_workspace,
            extra_path_rebases=[*rebases, *external_cases],
            event_callback=event_callback,
            cancel_check=cancel_check,
            cooperative_cancel=True,
            timeout_seconds=timeout_seconds,
        )
        payload = status_result.get("result") if status_result is not None else None
        if isinstance(payload, dict) and isinstance(payload.get("run_id"), str):
            last_run_id = payload["run_id"]
    finally:
        try:
            if exec_proc is not None:
                healthy = _finish_guest_invocation(staging_dir, exec_proc)
            _cleanup_staging_dir_best_effort(snapshot)
            if snapshot.exists():
                healthy = False
            if healthy and workspace_recorded:
                try:
                    if quick:
                        revision = platform_revision or _publish_quick_workspace_config(mirror, host_user_root, rebases)
                        _restore_platform_revision(status_result, revision)
                finally:
                    harvest_workspace(lease.staging_dir, clear=spec.kind != "case_create")
                if spec.kind == "case_create":
                    try:
                        if status_result is not None and exit_code in (0, 130):
                            # A late interrupt can exit 130 after Case Create emitted its frozen success.
                            completed = status_result.get("result")
                            if status_result.get("type") == "result" and isinstance(completed, dict) and completed.get("status") == "success":
                                exit_code = publish_sandbox_case(host_workspace=host_mount_root, staged_workspace=mirror, terminal_record=status_result, case_name=spec.case_name)
                    finally:
                        clear_workspace_mirror(mirror)
            elif workspace_staging and not workspace_recorded and healthy:
                clear_workspace_mirror(mirror)
        except BaseException:
            healthy = False
            raise
        finally:
            slot.finish(lease, last_run_id=last_run_id, healthy=healthy)
    if not healthy and exit_code != 130:
        raise _sandbox_unavailable("Windows Sandbox invocation cleanup could not be verified.", "Check `fsq sandbox status` before retrying.", details={"stage": "guest_cleanup"})
    recovered = None
    if quick and spec.save_case not in (None, False):
        recovered = _recover_sandbox_recorded_case_bytes(staging_dir=staging_dir, terminal_record=status_result, mounts=lease.mounts)
    _cleanup_staging_dir_best_effort(staging_dir)
    return SandboxExecutionOutcome(exit_code, status_result, stderr_text, recovered)


def _finish_guest_invocation(staging_dir: Path, exec_proc: subprocess.Popen[bytes]) -> bool:
    marker = staging_dir / "cleanup.marker"
    try:
        cancel_marker = staging_dir / "cancel.marker"
        if not marker.is_file() and not cancel_marker.is_file() and exec_proc.poll() is None:
            cancel_marker.touch()
            deadline = time.monotonic() + 25
            while not marker.is_file() and exec_proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
        if not marker.is_file():
            return False
        if exec_proc.poll() is None:
            try:
                exec_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                return False
        return True
    finally:
        _terminate_process_safely(exec_proc)


def _safe_wsb_directory(path: Path) -> Path:
    for entry in (path, *path.parents):
        if _is_wsb_redirection(entry):
            raise _sandbox_unavailable("Windows Sandbox Workspace staging encountered a redirected directory.", "Remove the conflicting redirection and retry.")
    return path


def _is_wsb_redirection(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_regular_wsb_file(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _publish_quick_workspace_config(mirror: Path, user_root: Path, rebases: Sequence[tuple[str, Path]]) -> str | None:
    staged_config = mirror / WINDOWS_CONFIG
    _safe_wsb_directory(staged_config.parent)
    if not staged_config.exists() and not staged_config.is_symlink():
        return None
    if not _is_regular_wsb_file(staged_config):
        raise _sandbox_unavailable("The guest Quick Test configuration is not an ordinary file.", "Inspect Windows Sandbox staging.")
    raw = yaml.safe_load(staged_config.read_bytes())
    target = raw.get("target") if isinstance(raw, dict) else None
    for guest, host in rebases:
        target = _rebase_guest_paths(target, guest_mount_root=guest, host_mount_root=host)
    return seed_sandbox_quick_test_workspace(WindowsWorkspaceTarget.model_validate(target), user_root)


def _restore_platform_revision(terminal_record: dict[str, object] | None, revision: str | None) -> None:
    payload = terminal_record.get("result") if terminal_record is not None else None
    if revision is not None and isinstance(payload, dict) and "platform_revision" in payload:
        payload["platform_revision"] = revision


def _cleanup_staging_dir_best_effort(staging_dir: Path) -> None:
    for attempt in range(8):
        if not staging_dir.exists():
            return
        shutil.rmtree(staging_dir, ignore_errors=True)
        if not staging_dir.exists():
            return
        if attempt < 7:
            time.sleep(0.25)


def _sandbox_unavailable(message: str, action: str, *, details: dict[str, object] | None = None) -> ApplicationError:
    return ApplicationError(
        code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
        category=ApplicationErrorCategory.UNAVAILABLE,
        message=message,
        action=action,
        details=details or {},
    )


_WINDOWS_24H2_MIN_BUILD = 26100


def _windows_build_number() -> int | None:
    get_version = getattr(sys, "getwindowsversion", None)
    if get_version is None:
        return None
    try:
        return int(get_version().build)
    except Exception:  # noqa: BLE001
        return None


def _locate_windows_system_executable(exe_name: str, bare_name: str, *, include_windows_apps: bool = False) -> Path | None:
    found = shutil.which(exe_name) or shutil.which(bare_name)
    if found:
        try:
            resolved = Path(found).resolve()
            if resolved.is_file():
                return resolved
        except OSError:
            pass
    candidates: list[Path] = []
    if include_windows_apps:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "Microsoft" / "WindowsApps" / exe_name)
    windir = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows"
    candidates.append(Path(windir) / "System32" / exe_name)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _resolve_wsb_executable() -> Path:
    wsb_executable = _locate_windows_system_executable("wsb.exe", "wsb", include_windows_apps=True)
    if wsb_executable is not None:
        return wsb_executable
    legacy_sandbox = _locate_windows_system_executable("WindowsSandbox.exe", "WindowsSandbox")
    if legacy_sandbox is not None:
        build_number = _windows_build_number()
        if build_number is not None and build_number >= _WINDOWS_24H2_MIN_BUILD:
            raise _sandbox_unavailable(
                "Windows Sandbox is enabled, but the Windows Sandbox CLI (wsb.exe) is not yet initialized on this host.",
                (
                    "Launch Windows Sandbox once from the Start menu (or run `WindowsSandbox.exe`) so Windows 11 installs and registers the Windows Sandbox CLI (`wsb.exe`), "
                    "wait for initialization to complete, close Windows Sandbox, and retry."
                ),
                details={"stage": "wsb_cli", "reason": "windows_sandbox_not_initialized"},
            )
        raise _sandbox_unavailable(
            "Legacy Windows Sandbox (WindowsSandbox.exe) is installed, but the Windows Sandbox CLI (wsb.exe) is missing on this host.",
            "Upgrade the host to Windows 11 24H2 or newer so wsb.exe is available for --sandbox wsb.",
            details={"stage": "wsb_cli", "reason": "legacy_windows_sandbox_without_cli"},
        )
    raise _sandbox_unavailable(
        "Windows Sandbox is not installed or not enabled on this host (neither wsb.exe nor WindowsSandbox.exe was found).",
        (
            'Enable "Windows Sandbox" in Windows Features or run as Administrator in PowerShell: '
            '`Enable-WindowsOptionalFeature -FeatureName "Containers-DisposableClientVM" -All -Online`, restart Windows, '
            "then launch Windows Sandbox once from the Start menu (or run `WindowsSandbox.exe`) so Windows finishes initializing the CLI and close it before retrying. "
            "On a Cloud PC or VM, verify nested virtualization is supported and the host runs Windows 11 24H2 or newer."
        ),
        details={"stage": "wsb_cli", "reason": "windows_sandbox_not_enabled"},
    )


def _run_wsb_command(wsb_executable: Path, args: Sequence[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(  # noqa: S603
            [str(wsb_executable), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _sandbox_unavailable(
            "Windows Sandbox command timed out.",
            "Ensure the host desktop is unlocked, virtualization is healthy, and retry.",
            details={"stage": args[0] if args else "wsb"},
        ) from exc
    except OSError as exc:
        raise _sandbox_unavailable(
            "Unable to invoke Windows Sandbox CLI (wsb.exe).",
            "Verify Windows Sandbox is enabled and accessible from the current user session.",
            details={"stage": args[0] if args else "wsb"},
        ) from exc
    if check and completed.returncode != 0:
        details: dict[str, object] = {
            "stage": args[0] if args else "wsb",
            "exit_code": completed.returncode,
            **_exit_code_details("wsb", completed.returncode),
        }
        raise _sandbox_unavailable(
            "Windows Sandbox operation failed.",
            "Ensure the Windows host session is unlocked, virtualization is enabled, and no conflicting Sandbox state exists.",
            details=details,
        )
    return completed


def _terminate_process_safely(proc: subprocess.Popen[bytes] | None, *, wait_timeout: float = 5.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
        else:
            proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _ensure_no_running_sandboxes(wsb_executable: Path) -> None:
    completed = _run_wsb_command(wsb_executable, ["list", "--raw"], timeout=15.0, check=True)
    raw = (completed.stdout or "").strip()
    if not raw:
        return
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise _sandbox_unavailable(
            "Windows Sandbox CLI returned an unreadable environment list.",
            "Verify wsb.exe health (`wsb list --raw`) and retry.",
            details={"stage": "list"},
        ) from exc
    if not isinstance(parsed, dict):
        raise _sandbox_unavailable(
            "Windows Sandbox CLI returned an unexpected environment list format.",
            "Verify wsb.exe health (`wsb list --raw`) and retry.",
            details={"stage": "list"},
        )
    environments = parsed.get("WindowsSandboxEnvironments")
    if isinstance(environments, list) and environments:
        raise _sandbox_unavailable(
            "Another Windows Sandbox instance is already running.",
            "Close or stop the active Windows Sandbox session (`wsb stop --id <ID>`) before running FSQ with --sandbox wsb.",
            details={"running_count": len(environments)},
        )


def _resolve_initialized_host_workspace(current_directory: Path, user_config_root: Path | None) -> tuple[Path, str]:
    resolved = current_directory.expanduser().resolve()
    resolved_user_root = (user_config_root or Path.home() / ".fsq").expanduser().resolve()
    if user_config_root is None:
        resolved = require_initialized_workspace(WorkspaceRequest(current_directory=current_directory)).workspace.resolve()
    try:
        entries = list_workspace_registry(resolved_user_root)
    except ConfigurationError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.CONFIGURATION_INVALID,
            category=ApplicationErrorCategory.CONFIGURATION,
            message="Local FSQ user configuration is invalid.",
            action="Repair ~/.fsq/config.yaml and retry.",
        ) from exc
    entry = next((item for item in entries if item.root_path.resolve() == resolved), None)
    if entry is None:
        raise ApplicationError(
            code=ApplicationErrorCode.WORKSPACE_NOT_INITIALIZED,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="The current directory is not an initialized FSQ Workspace.",
            action="Run 'fsq init' here or change to an initialized FSQ Workspace.",
            details={"current_directory": str(resolved), "workspace": str(resolved)},
        )
    if user_config_root is not None:
        try:
            status = inspect_registered_workspace(entry.name, resolved_user_root)
        except Exception as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.WORKSPACE_NOT_INITIALIZED,
                category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
                message="The registered FSQ Workspace is unavailable.",
                action="Repair it in Control Plane or initialize a valid workspace root.",
                details={"workspace": str(resolved)},
            ) from exc
        if status.status == "unavailable":
            raise ApplicationError(
                code=ApplicationErrorCode.WORKSPACE_NOT_INITIALIZED,
                category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
                message="The registered FSQ Workspace has no valid platform configuration.",
                action="Add or repair a platform configuration.",
                details={"workspace": str(resolved)},
            )
    return resolved, entry.name


def _prepare_quick_test_host_root(user_config_root: Path) -> tuple[Path, bool]:
    if not user_config_root.is_absolute() or any(path.is_symlink() for path in (user_config_root, *user_config_root.parents)):
        raise ApplicationError(
            code=ApplicationErrorCode.QUICK_TEST_WORKSPACE_CONFLICT,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="The dedicated Quick Test Workspace cannot be safely used.",
            action="Resolve the ~/.fsq/quick-test path conflict before retrying.",
            details={"reason": "unsafe_root"},
        )
    candidate_root = user_config_root / "quick-test"
    if candidate_root.is_symlink():
        raise ApplicationError(
            code=ApplicationErrorCode.QUICK_TEST_WORKSPACE_CONFLICT,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="The dedicated Quick Test Workspace cannot be safely used.",
            action="Resolve the ~/.fsq/quick-test path conflict before retrying.",
            details={"reason": "unsafe_root"},
        )
    root = candidate_root.resolve()
    try:
        entries = list_workspace_registry(user_config_root)
    except ConfigurationError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.QUICK_TEST_PREREQUISITES,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message="Quick Test execution prerequisites could not be validated.",
            action="Recheck Provider and local user configuration.",
        ) from exc
    matching = [entry for entry in entries if entry.name.casefold() == "quick-test" or entry.root_path.resolve() == root]
    if any(entry.name.casefold() != "quick-test" or entry.root_path.resolve() != root for entry in matching):
        raise ApplicationError(
            code=ApplicationErrorCode.QUICK_TEST_WORKSPACE_CONFLICT,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="The dedicated Quick Test Workspace conflicts with an existing Workspace registration.",
            action="Resolve the conflicting Workspace entry in ~/.fsq/config.yaml before retrying.",
            details={"reason": "identity_conflict"},
        )
    return root, bool(matching)


def _discover_active_site_packages_dirs() -> tuple[Path, ...]:
    raw_candidates = [entry for entry in sys.path if entry]
    venv_site = Path(sys.prefix) / "Lib" / "site-packages"
    raw_candidates.append(str(venv_site))
    try:
        raw_candidates.extend(site.getsitepackages())
    except AttributeError:
        pass
    if getattr(site, "ENABLE_USER_SITE", False):
        try:
            user_site = site.getusersitepackages()
        except Exception:  # noqa: BLE001
            user_site = ""
        if isinstance(user_site, str) and user_site:
            raw_candidates.append(user_site)

    discovered: list[Path] = []
    seen_keys: set[str] = set()
    for raw in raw_candidates:
        candidate = Path(raw)
        if candidate.name.casefold() != "site-packages":
            continue
        try:
            if not candidate.is_dir():
                continue
            resolved = candidate.resolve()
            if not resolved.is_dir():
                continue
        except OSError:
            continue
        norm_key = os.path.normcase(str(resolved))
        if norm_key not in seen_keys:
            seen_keys.add(norm_key)
            discovered.append(resolved)
    return tuple(discovered)


def _discover_python_mounts() -> tuple[Path, tuple[Path, ...], Path | None]:
    python_base = Path(sys.base_prefix).resolve()
    if not (python_base / "python.exe").is_file():
        raise _sandbox_unavailable(
            "Host base Python installation could not be located for Windows Sandbox mounting.",
            "Run FSQ from a standard Windows Python or virtual environment with a valid base python.exe.",
        )

    site_candidates = _discover_active_site_packages_dirs()
    if not site_candidates:
        raise _sandbox_unavailable(
            "Host Python site-packages directory could not be located for Windows Sandbox mounting.",
            "Verify the active Python environment contains a readable site-packages directory.",
        )

    import fsq_agent

    fsq_pkg_parent = Path(fsq_agent.__file__).resolve().parent.parent
    package_root = None if any(_is_subpath(fsq_pkg_parent, site_dir) for site_dir in site_candidates) else fsq_pkg_parent
    return python_base, site_candidates, package_root


def _build_guest_cli_args(
    spec: SandboxCommandSpec,
    *,
    host_mount_root: Path,
    guest_mount_root: str,
    guest_app: str | None = None,
) -> tuple[list[tuple[str, Path]], list[str]]:
    args: list[str] = ["--output", "jsonl"]
    if spec.non_interactive:
        args.append("--non-interactive")

    if spec.kind == "quick_test_run":
        args.extend(["quick-test", "run", "--platform", "windows", "--goal", spec.goal or ""])
        if guest_app is not None:
            args.extend(["--app", guest_app])
        if spec.target_id is not None:
            args.extend(["--target-id", spec.target_id])
        if spec.url is not None:
            args.extend(["--url", spec.url])
        if spec.launch_args or spec.window_title_re is not None:
            args.extend(["--spec", rf"{_GUEST_OUT_DIR}\_guest_spec.json"])
        return [], args
    if spec.kind == "case_create":
        args.extend(["case", "create", "--platform", "windows", "--goal", spec.goal or ""])
        if spec.case_name is not None:
            args.extend(["--name", spec.case_name])
        return [], args

    if spec.kind == "quick_test_replay":
        raw_paths = list(spec.case_paths) if spec.case_paths else ([spec.case_path] if spec.case_path is not None else [])
        if not raw_paths:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_NOT_FOUND,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="Case not found.",
                action="Provide an existing *.fsq.yaml Case path.",
            )
        external_files: list[tuple[str, Path]] = []
        guest_case_args: list[str] = []
        for idx, raw_case_path in enumerate(raw_paths):
            resolved_case = _resolve_host_case_path_for_sandbox(raw_case_path, workspace_root=host_mount_root, current_directory=spec.current_directory)
            if resolved_case is None:
                raise ApplicationError(
                    code=ApplicationErrorCode.CASE_NOT_FOUND,
                    category=ApplicationErrorCategory.REQUEST_VALIDATION,
                    message=f"Case not found: {raw_case_path}",
                    action="Provide an existing *.fsq.yaml Case path.",
                )
            if _is_subpath(resolved_case, host_mount_root):
                rel = resolved_case.relative_to(host_mount_root)
                run_input = replay_run_input(rel)
                guest_case_args.append(str(Path(_GUEST_RUN_CASE_DIR) / run_input) if run_input is not None else str(Path(guest_mount_root) / rel))
            else:
                staged_rel = f"{idx:03d}_{resolved_case.name}" if len(raw_paths) > 1 else resolved_case.name
                guest_case_str = rf"{_GUEST_CASE_FILE_DIR}\{staged_rel}"
                external_files.append((guest_case_str, resolved_case))
                guest_case_args.append(guest_case_str)
        args.extend(["quick-test", "replay", *guest_case_args])
        if guest_app is not None:
            args.extend(["--app", guest_app])
        if spec.target_id is not None:
            args.extend(["--device", spec.target_id])
        if spec.url is not None:
            args.extend(["--url", spec.url])
        if spec.fail_fast:
            args.append("--fail-fast")
        if spec.junit_xml_path is not None:
            args.extend(["--junit-xml", rf"{_GUEST_OUT_DIR}\_suite_junit.xml"])
        if spec.markdown_summary_path is not None:
            args.extend(["--markdown-summary", rf"{_GUEST_OUT_DIR}\_suite_summary.md"])
        if spec.launch_args or spec.window_title_re is not None:
            args.extend(["--spec", rf"{_GUEST_OUT_DIR}\_guest_spec.json"])
        return external_files, args

    if spec.case_path is None:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_NOT_FOUND,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Case not found.",
            action="Provide an existing *.fsq.yaml Case path.",
        )
    resolved_case = _resolve_host_case_path_for_sandbox(spec.case_path, workspace_root=host_mount_root, current_directory=spec.current_directory)
    if resolved_case is None:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_NOT_FOUND,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=f"Case not found: {spec.case_path}",
            action="Provide an existing *.fsq.yaml Case path.",
        )
    if _is_subpath(resolved_case, host_mount_root):
        rel = resolved_case.relative_to(host_mount_root)
        guest_case_str = str(Path(guest_mount_root) / rel)
        external_files = []
    else:
        guest_case_str = rf"{_GUEST_CASE_FILE_DIR}\{resolved_case.name}"
        external_files = [(guest_case_str, resolved_case)]
    args.extend(["case", "test", guest_case_str, "--platform", "windows"])
    if spec.suggest:
        args.append("--suggest")
    return external_files, args


def _resolve_host_case_path_for_sandbox(case_path: Path, *, workspace_root: Path, current_directory: Path) -> Path | None:
    cases_dir = workspace_root / "cases" / "windows"
    candidates = [case_path] if case_path.is_absolute() else [cases_dir / case_path, current_directory / case_path]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _prepare_guest_user_config_snapshot(
    *,
    host_user_root: Path,
    snapshot_dir: Path,
    workspace_name: str,
    guest_mount_root: str,
    include_workspace_entry: bool,
) -> None:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    host_cfg_path = host_user_root / "config.yaml"
    try:
        user_cfg = load_user_provider_config(host_user_root)
    except ConfigurationError as exc:
        # Missing/corrupt provider credentials should not block provider-free strict `case test --sandbox wsb`,
        # whereas a malformed/unreadable host `config.yaml` must fail fast.
        if host_cfg_path.is_file() and "provider" not in exc.context:
            raise ApplicationError(
                code=ApplicationErrorCode.CONFIGURATION_INVALID,
                category=ApplicationErrorCategory.CONFIGURATION,
                message="Local FSQ user configuration is invalid.",
                action="Repair ~/.fsq/config.yaml or reconfigure your Provider before retrying.",
            ) from exc
        user_cfg = None
    provider_dump = user_cfg.model_dump(mode="json").get("provider") if user_cfg is not None else None
    workspaces_dump = [{"name": workspace_name, "root_path": guest_mount_root}] if include_workspace_entry else []
    guest_doc = {
        "version": 3,
        "provider": provider_dump,
        "workspaces": workspaces_dump,
    }
    (snapshot_dir / "config.yaml").write_text(yaml.safe_dump(guest_doc, sort_keys=False), encoding="utf-8")

    host_auth = host_user_root / "auth"
    if host_auth.is_dir():
        dst_auth = snapshot_dir / "auth"
        dst_auth.mkdir(parents=True, exist_ok=True)
        for item in host_auth.iterdir():
            if item.is_file() and not item.is_symlink():
                shutil.copy2(item, dst_auth / item.name)


def _stage_runtime_dlls(
    *,
    vc_dll_dir: Path,
    python_base: Path | None,
    site_packages: Path | Sequence[Path] | None,
) -> None:
    site_dirs = _normalize_site_packages_dirs(site_packages)
    windir = Path(os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR") or r"C:\Windows")
    search_dirs: list[Path] = [windir / "System32"]
    if python_base is not None:
        search_dirs.append(python_base)
    for site_dir in site_dirs:
        search_dirs.extend([site_dir / "Pythonwin", site_dir / "pywin32_system32"])

    def find_dll(dll_name: str) -> Path | None:
        for directory in search_dirs:
            candidate = directory / dll_name
            if candidate.is_file():
                return candidate
        return None

    missing_required: list[str] = []
    for dll_name in _REQUIRED_VC_RUNTIME_DLLS:
        source = find_dll(dll_name)
        if source is None:
            missing_required.append(dll_name)
        else:
            shutil.copy2(source, vc_dll_dir / dll_name)

    if missing_required:
        raise _sandbox_unavailable(
            "Required host Windows C++/MFC runtime DLLs for Sandbox execution could not be located.",
            "Install the Microsoft Visual C++ Redistributable (x64) and pywin32 on the host, then retry.",
            details={"stage": "runtime_dlls", "missing_dlls": missing_required},
        )

    for dll_name in _OPTIONAL_VC_RUNTIME_DLLS:
        source = find_dll(dll_name)
        if source is not None:
            shutil.copy2(source, vc_dll_dir / dll_name)

    staged_pywin32_dlls: set[str] = set()
    for site_dir in site_dirs:
        pywin32_sys32 = site_dir / "pywin32_system32"
        if pywin32_sys32.is_dir():
            for item in sorted(pywin32_sys32.glob("*.dll")):
                dll_key = item.name.casefold()
                if item.is_file() and not item.is_symlink() and dll_key not in staged_pywin32_dlls:
                    shutil.copy2(item, vc_dll_dir / item.name)
                    staged_pywin32_dlls.add(dll_key)


def _stage_sandbox_files(
    *,
    staging_dir: Path,
    guest_cwd: str,
    guest_cli_args: Sequence[str],
    include_package_root: bool,
    python_base: Path | None = None,
    site_packages: Path | Sequence[Path] | None = None,
    external_case_file: Path | None = None,
    external_case_files: Sequence[tuple[str, Path]] = (),
    guest_out_dir: str = _GUEST_OUT_DIR,
    guest_snapshot: str = _GUEST_HOST_FSQ_SNAPSHOT,
    guest_workspace_root: str = _GUEST_WORKSPACE_ROOT,
    sandbox_reused: bool | None = None,
) -> None:
    site_dirs = _normalize_site_packages_dirs(site_packages)
    guest_site_dirs = tuple(_guest_site_mount_path(idx) for idx in range(max(len(site_dirs), 1)))
    py_shim_dir = staging_dir / "py_shim"
    py_shim_dir.mkdir(parents=True, exist_ok=True)
    (py_shim_dir / "sitecustomize.py").write_text(_render_sitecustomize_source(guest_site_dirs=guest_site_dirs, guest_workspace_root=guest_workspace_root), encoding="utf-8")
    (staging_dir / "guest_bootstrap.py").write_text(_render_guest_bootstrap_source(guest_out_dir=guest_out_dir, guest_snapshot=guest_snapshot), encoding="utf-8")
    (staging_dir / "command.json").write_text(
        json.dumps({"cwd": guest_cwd, "cli_args": list(guest_cli_args), "sandbox_reused": sandbox_reused}, ensure_ascii=False),
        encoding="utf-8",
    )
    staged_pairs = list(external_case_files)
    if external_case_file is not None and not staged_pairs:
        staged_pairs.append((rf"{_GUEST_CASE_FILE_DIR}\{external_case_file.name}", external_case_file))
    if staged_pairs:
        case_src_dir = staging_dir / "case_src"
        case_src_dir.mkdir(parents=True, exist_ok=True)
        for guest_path, host_path in staged_pairs:
            staged_name = PureWindowsPath(guest_path).name
            try:
                shutil.copy2(host_path, case_src_dir / staged_name)
            except OSError as exc:
                raise ApplicationError(
                    code=ApplicationErrorCode.CASE_NOT_FOUND,
                    category=ApplicationErrorCategory.REQUEST_VALIDATION,
                    message=f"Unable to read Case file for Sandbox staging: {host_path}",
                    action="Verify the Case file exists and is readable, then retry.",
                ) from exc
    if sandbox_reused is not True:
        _stage_sandbox_runtime(staging_dir, python_base, site_packages)
    py_paths = [rf"{guest_out_dir}\py_shim"]
    if include_package_root:
        py_paths.append(_GUEST_PACKAGE_ROOT)
    for guest_site in guest_site_dirs:
        py_paths.extend(
            [
                guest_site,
                rf"{guest_site}\win32",
                rf"{guest_site}\win32\lib",
                rf"{guest_site}\Pythonwin",
            ]
        )
    path_entries = [
        rf"{_GUEST_OUT_DIR}\vc_dlls",
        _GUEST_PY_BASE,
        rf"{_GUEST_PY_BASE}\Scripts",
    ]
    for guest_site in guest_site_dirs:
        path_entries.extend(
            [
                rf"{guest_site}\pywin32_system32",
                rf"{guest_site}\win32",
                rf"{guest_site}\Pythonwin",
            ]
        )
    path_entries.append("%PATH%")
    user_lines = [
        "@echo off",
        "setlocal",
        'set "PYTHONUTF8=1"',
        'set "PYTHONIOENCODING=utf-8"',
        f'set "PYTHONPATH={";".join(py_paths)}"',
        f'set "PATH={";".join(path_entries)}"',
        rf"{_GUEST_PY_BASE}\python.exe {guest_out_dir}\guest_bootstrap.py > {guest_out_dir}\boot_stdout.log 2>&1",
    ]
    (staging_dir / "_user_run.cmd").write_bytes(("\r\n".join(user_lines) + "\r\n").encode("ascii"))


def _stage_sandbox_runtime(staging_dir: Path, python_base: Path | None, site_packages: Path | Sequence[Path] | None) -> None:
    vc_dll_dir = staging_dir / "vc_dlls"
    vc_dll_dir.mkdir(parents=True, exist_ok=True)
    _stage_runtime_dlls(vc_dll_dir=vc_dll_dir, python_base=python_base, site_packages=site_packages)
    setup_lines = [
        "@echo off",
        rf'if exist "{_GUEST_OUT_DIR}\vc_dlls\*.dll" (copy /Y "{_GUEST_OUT_DIR}\vc_dlls\*.dll" C:\Windows\System32\ >nul || exit /b 1)',
    ]
    (staging_dir / "_setup.cmd").write_bytes(("\r\n".join(setup_lines) + "\r\n").encode("ascii"))


def _rewrite_workspace_config_root_path(config_path: Path, new_root_path: str, *, app_path_rebases: Sequence[tuple[str, str]] = ()) -> None:
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.CONFIGURATION_INVALID,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="Host Windows Workspace configuration could not be parsed for Sandbox execution.",
            action="Inspect and repair .fsq/config/config.windows.yaml before retrying.",
            details={"config_path": str(config_path)},
        ) from exc
    if not isinstance(raw, dict):
        raise ApplicationError(
            code=ApplicationErrorCode.CONFIGURATION_INVALID,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="Host Windows Workspace configuration must be a YAML mapping.",
            action="Inspect and repair .fsq/config/config.windows.yaml before retrying.",
            details={"config_path": str(config_path)},
        )
    raw["root_path"] = new_root_path
    target = raw.get("target")
    if isinstance(target, dict) and isinstance(target.get("app_path"), str):
        executable = PureWindowsPath(target["app_path"])
        for source, dest in app_path_rebases:
            if executable.is_relative_to(PureWindowsPath(source)):
                relative = executable.relative_to(PureWindowsPath(source))
                target["app_path"] = str(PureWindowsPath(dest, relative))
                break
    try:
        _atomic_write_bytes(config_path, yaml.safe_dump(raw, sort_keys=False, allow_unicode=True).encode("utf-8"))
    except OSError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.INTERNAL_ERROR,
            category=ApplicationErrorCategory.INTERNAL,
            message="Unable to update host Windows Workspace configuration for Sandbox execution.",
            action="Ensure .fsq/config/config.windows.yaml is writable and retry.",
            details={"config_path": str(config_path)},
        ) from exc


def _restore_host_workspace_config(*, win_cfg_path: Path, original_bytes: bytes | None, host_mount_root: Path) -> None:
    try:
        if original_bytes is not None:
            _atomic_write_bytes(win_cfg_path, original_bytes)
        elif win_cfg_path.is_file():
            _rewrite_workspace_config_root_path(win_cfg_path, str(host_mount_root.resolve()))
    except OSError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.INTERNAL_ERROR,
            category=ApplicationErrorCategory.INTERNAL,
            message="Failed to restore host Windows Workspace configuration after Sandbox execution.",
            action=f"Verify root_path in {win_cfg_path} points to {host_mount_root.resolve()}.",
            details={"config_path": str(win_cfg_path), "expected_root_path": str(host_mount_root.resolve())},
        ) from exc


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _start_sandbox_instance(wsb_executable: Path, *, mounts: Sequence[QuickTestSandboxMount] = ()) -> str:
    config_xml = render_wsb_config_xml(mounts)
    completed = _run_wsb_command(wsb_executable, ["start", "--config", config_xml, "--raw"], timeout=90.0)
    try:
        parsed = json.loads(completed.stdout or "")
        sandbox_id = parsed.get("Id") if isinstance(parsed, dict) else None
    except ValueError as exc:
        raise _sandbox_unavailable(
            "Windows Sandbox returned an unreadable startup response.",
            "Verify wsb.exe health and retry.",
            details={"stage": "start"},
        ) from exc
    if not isinstance(sandbox_id, str) or not sandbox_id.strip():
        raise _sandbox_unavailable(
            "Windows Sandbox did not return a valid environment ID.",
            "Verify Windows Sandbox is enabled and retry.",
            details={"stage": "start"},
        )
    return sandbox_id.strip()


def _read_guest_setup_stderr(staging_dir: Path, index: int, host_stderr: str) -> str:
    stderr_path = staging_dir / f"_setup_stderr_{index}.log"
    if stderr_path.is_file():
        text = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            return text
    stdout_path = staging_dir / f"_setup_stdout_{index}.log"
    if stdout_path.is_file():
        text = stdout_path.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            return text
    return host_stderr


def _parse_wsb_raw_exit_code(stdout: str | None) -> int | None:
    raw = (stdout or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("ExitCode"), int) and not isinstance(parsed.get("ExitCode"), bool):
        return int(parsed["ExitCode"])
    return None


def _raise_sandbox_setup_failed(*, index: int, exit_code: int, stderr_raw: str) -> NoReturn:
    raise ApplicationError(
        code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
        category=ApplicationErrorCategory.UNAVAILABLE,
        message=f"Windows Sandbox setup command #{index + 1} failed with exit code {exit_code}.",
        action="Fix the failing sandbox.setup command and retry.",
        details={
            "stage": "sandbox_setup",
            "reason": "setup_failed",
            "command_index": index,
            "exit_code": exit_code,
            "stderr_excerpt": sanitize_setup_stderr(stderr_raw),
            **_exit_code_details("exec", exit_code),
        },
    )


def _write_sandbox_setup_command_script(staging_dir: Path, index: int, command: str) -> None:
    (staging_dir / f"_setup_inner_{index}.cmd").write_bytes(f"@echo off\r\n{command}\r\n".encode())
    wrapper_lines = [
        "@echo off",
        rf"cmd.exe /d /c {_GUEST_OUT_DIR}\_setup_inner_{index}.cmd 1>{_GUEST_OUT_DIR}\_setup_stdout_{index}.log 2>{_GUEST_OUT_DIR}\_setup_stderr_{index}.log",
        'set "__FSQ_RC=%ERRORLEVEL%"',
        rf"(echo(%__FSQ_RC%) 1>{_GUEST_OUT_DIR}\_setup_rc_{index}.tmp",
        rf"move /Y {_GUEST_OUT_DIR}\_setup_rc_{index}.tmp {_GUEST_OUT_DIR}\_setup_rc_{index}.txt 1>nul 2>nul",
        "exit /b %__FSQ_RC%",
    ]
    (staging_dir / f"_setup_cmd_{index}.cmd").write_bytes(("\r\n".join(wrapper_lines) + "\r\n").encode())


def _write_sandbox_setup_scripts(staging_dir: Path, commands: Sequence[str]) -> None:
    for index, command in enumerate(commands):
        _write_sandbox_setup_command_script(staging_dir, index, command)


def _run_sandbox_setup_commands(
    wsb_executable: Path,
    *,
    sandbox_id: str,
    commands: Sequence[str],
    timeout_seconds: int,
    staging_dir: Path | None = None,
    wait_for_guest_rc: bool | None = None,
) -> None:
    """Execute sandbox.setup commands sequentially inside the guest under a total timeout."""
    deadline = time.monotonic() + float(timeout_seconds)
    for index, command in enumerate(commands):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ApplicationError(
                code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                category=ApplicationErrorCategory.UNAVAILABLE,
                message=f"Windows Sandbox setup timed out after {timeout_seconds}s before command #{index + 1}.",
                action="Optimize sandbox.setup commands or increase sandbox.setup_timeout_seconds.",
                details={
                    "stage": "sandbox_setup",
                    "reason": "setup_timeout",
                    "command_index": index,
                    "timeout_seconds": timeout_seconds,
                },
            )
        if staging_dir is not None:
            for stale_name in (
                f"_setup_rc_{index}.txt",
                f"_setup_rc_{index}.tmp",
                f"_setup_stdout_{index}.log",
                f"_setup_stderr_{index}.log",
            ):
                stale_path = staging_dir / stale_name
                if stale_path.exists():
                    stale_path.unlink(missing_ok=True)
            inner_script = staging_dir / f"_setup_inner_{index}.cmd"
            wrapper_script = staging_dir / f"_setup_cmd_{index}.cmd"
            if not (inner_script.is_file() and wrapper_script.is_file()):
                _write_sandbox_setup_command_script(staging_dir, index, command)
            exec_cmd = [
                str(wsb_executable),
                "exec",
                "--id",
                sandbox_id,
                "-r",
                "ExistingLogin",
                "-c",
                rf"cmd.exe /d /c {_GUEST_OUT_DIR}\_setup_cmd_{index}.cmd",
                "--raw",
            ]
        else:
            exec_cmd = [str(wsb_executable), "exec", "--id", sandbox_id, "-r", "ExistingLogin", "-c", f"cmd.exe /c {command}", "--raw"]
        try:
            completed = subprocess.run(  # noqa: S603
                exec_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=remaining,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stderr_raw = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            if staging_dir is not None:
                stderr_raw = _read_guest_setup_stderr(staging_dir, index, stderr_raw)
            raise ApplicationError(
                code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                category=ApplicationErrorCategory.UNAVAILABLE,
                message=f"Windows Sandbox setup command #{index + 1} timed out after {timeout_seconds}s.",
                action="Inspect the failing sandbox.setup command or increase sandbox.setup_timeout_seconds.",
                details={
                    "stage": "sandbox_setup",
                    "reason": "setup_timeout",
                    "command_index": index,
                    "timeout_seconds": timeout_seconds,
                    "stderr_excerpt": sanitize_setup_stderr(stderr_raw),
                },
            ) from exc
        except OSError as exc:
            raise ApplicationError(
                code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                category=ApplicationErrorCategory.UNAVAILABLE,
                message=f"Windows Sandbox setup command #{index + 1} could not be executed.",
                action="Verify wsb.exe availability and retry.",
                details={
                    "stage": "sandbox_setup",
                    "reason": "setup_exec_error",
                    "command_index": index,
                    "exception_type": type(exc).__name__,
                },
            ) from exc
        if completed.returncode != 0:
            stderr_raw = _read_guest_setup_stderr(staging_dir, index, completed.stderr or "") if staging_dir is not None else (completed.stderr or "")
            _raise_sandbox_setup_failed(index=index, exit_code=completed.returncode, stderr_raw=stderr_raw)
        raw_json_rc = _parse_wsb_raw_exit_code(completed.stdout)
        if raw_json_rc is not None:
            guest_rc = raw_json_rc
            if staging_dir is not None:
                rc_path = staging_dir / f"_setup_rc_{index}.txt"
                if raw_json_rc != 0 and getattr(subprocess.run, "__module__", "") == "subprocess":
                    flush_deadline = min(deadline, time.monotonic() + 0.5)
                    for _ in range(10):
                        if (_read_guest_setup_stderr(staging_dir, index, "") and rc_path.is_file()) or time.monotonic() >= flush_deadline:
                            break
                        time.sleep(0.05)
                if rc_path.is_file():
                    raw_rc = rc_path.read_text(encoding="utf-8", errors="replace").strip()
                    try:
                        guest_rc = int(raw_rc)
                    except ValueError:
                        guest_rc = raw_json_rc
            if guest_rc != 0:
                guest_stderr = _read_guest_setup_stderr(staging_dir, index, completed.stderr or "") if staging_dir is not None else (completed.stderr or "")
                _raise_sandbox_setup_failed(index=index, exit_code=guest_rc, stderr_raw=guest_stderr)
        elif staging_dir is not None:
            rc_path = staging_dir / f"_setup_rc_{index}.txt"
            should_poll = wait_for_guest_rc if wait_for_guest_rc is not None else (getattr(subprocess.run, "__module__", "") == "subprocess")
            if should_poll:
                while not rc_path.is_file():
                    if time.monotonic() >= deadline:
                        guest_stderr = _read_guest_setup_stderr(staging_dir, index, completed.stderr or "")
                        raise ApplicationError(
                            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                            category=ApplicationErrorCategory.UNAVAILABLE,
                            message=f"Windows Sandbox setup command #{index + 1} timed out after {timeout_seconds}s.",
                            action="Inspect the failing sandbox.setup command or increase sandbox.setup_timeout_seconds.",
                            details={
                                "stage": "sandbox_setup",
                                "reason": "setup_timeout",
                                "command_index": index,
                                "timeout_seconds": timeout_seconds,
                                "stderr_excerpt": sanitize_setup_stderr(guest_stderr),
                            },
                        )
                    time.sleep(0.05)
            if rc_path.is_file():
                raw_rc = rc_path.read_text(encoding="utf-8", errors="replace").strip()
                try:
                    guest_rc = int(raw_rc)
                except ValueError:
                    guest_rc = -1
                if guest_rc != 0:
                    guest_stderr = _read_guest_setup_stderr(staging_dir, index, completed.stderr or "")
                    _raise_sandbox_setup_failed(index=index, exit_code=guest_rc, stderr_raw=guest_stderr)


def strip_sandbox_paths_from_case_yaml(
    raw_yaml: str,
    *,
    guest_prefixes: Sequence[str] = (_GUEST_AUTO_APP_DIR, _GUEST_OUT_DIR, _GUEST_WORKSPACE_ROOT, _GUEST_QUICK_TEST_ROOT),
) -> str:
    """Strip any guest sandbox paths from a recorded Case YAML header before host-side --save promotion."""
    docs = list(yaml.safe_load_all(raw_yaml))
    if not docs or not isinstance(docs[0], dict):
        return raw_yaml
    header = docs[0]
    normalized_prefixes = tuple(prefix.rstrip("\\/").casefold() for prefix in guest_prefixes if prefix)
    app_id = header.get("appId")
    if isinstance(app_id, str):
        lowered = app_id.replace("/", "\\").casefold()
        if any(lowered == p or lowered.startswith(p + "\\") for p in normalized_prefixes) or "\\" in app_id or ":" in app_id:
            header.pop("appId", None)
    for forbidden_key in ("sandbox", "mounts", "setup"):
        header.pop(forbidden_key, None)
    if len(docs) == 1:
        return yaml.safe_dump(header, sort_keys=False, allow_unicode=True)
    return "---\n".join(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True) for doc in docs)


def _recover_sandbox_recorded_case_bytes(
    *,
    staging_dir: Path,
    terminal_record: dict[str, object] | None,
    mounts: Sequence[QuickTestSandboxMount],
) -> bytes | None:
    if not isinstance(terminal_record, dict) or terminal_record.get("type") != "result":
        return None
    result_payload = terminal_record.get("result")
    if not isinstance(result_payload, dict) or result_payload.get("status") != "success":
        return None
    if result_payload.get("recording_draft") is True:
        return None
    candidate_raw = result_payload.get("candidate_case_path")
    if not isinstance(candidate_raw, str) or not candidate_raw.strip():
        return None
    candidate_path = Path(candidate_raw)
    if not candidate_path.is_file():
        return None
    try:
        staged_copy = staging_dir / _GUEST_RECORDED_STAGING_FILE
        shutil.copy2(candidate_path, staged_copy)
        raw_text = staged_copy.read_text(encoding="utf-8")
    except OSError:
        return None
    guest_prefixes = [_GUEST_AUTO_APP_DIR, _GUEST_OUT_DIR, _GUEST_WORKSPACE_ROOT, _GUEST_QUICK_TEST_ROOT, *(m.guest for m in mounts)]
    cleaned_text = strip_sandbox_paths_from_case_yaml(raw_text, guest_prefixes=guest_prefixes)
    return cleaned_text.encode("utf-8")


def _share_sandbox_folders(
    wsb_executable: Path,
    *,
    sandbox_id: str,
    staging_dir: Path,
    python_base: Path,
    site_packages: Path | Sequence[Path],
    package_root: Path | None,
    snapshot_fsq_dir: Path,
    host_mount_root: Path,
    guest_mount_root: str,
) -> None:
    site_dirs = _normalize_site_packages_dirs(site_packages)
    shares: list[tuple[Path, str, bool]] = [
        (staging_dir, _GUEST_OUT_DIR, True),
        (python_base, _GUEST_PY_BASE, False),
        *((site_dir, _guest_site_mount_path(idx), False) for idx, site_dir in enumerate(site_dirs)),
        (snapshot_fsq_dir, _GUEST_HOST_FSQ_SNAPSHOT, False),
        (host_mount_root, guest_mount_root, True),
    ]
    if package_root is not None:
        shares.append((package_root, _GUEST_PACKAGE_ROOT, False))
    for host_path, guest_path, writable in shares:
        _share_wsb_folder(wsb_executable, sandbox_id, host_path, guest_path, writable=writable)


def _share_wsb_folder(wsb_executable: Path, sandbox_id: str, host_path: Path, guest_path: str, *, writable: bool) -> None:
    cmd = ["share", "--id", sandbox_id, "-f", str(host_path), "-s", guest_path]
    if writable:
        cmd.append("--allow-write")
    cmd.append("--raw")
    _run_wsb_command(wsb_executable, cmd, timeout=30.0)


def _connect_and_background_sandbox_window(wsb_executable: Path, *, sandbox_id: str) -> subprocess.Popen[bytes]:
    saved_fg = _get_foreground_hwnd()
    try:
        proc = subprocess.Popen(  # noqa: S603
            [str(wsb_executable), "connect", "--id", sandbox_id],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise _sandbox_unavailable(
            "Failed to launch Windows Sandbox interactive session client.",
            "Ensure the Windows host has an unlocked interactive desktop session.",
            details={"stage": "connect"},
        ) from exc

    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        hwnd = _find_sandbox_client_hwnd()
        if hwnd:
            _send_window_to_bottom_restore_foreground(hwnd, saved_fg)
            break
        if proc.poll() is not None and proc.returncode != 0:
            break
        time.sleep(0.25)
    return proc


def _wait_for_existing_login_session(wsb_executable: Path, *, sandbox_id: str) -> None:
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        completed = _run_wsb_command(
            wsb_executable,
            ["exec", "--id", sandbox_id, "-r", "ExistingLogin", "-c", "cmd.exe /c exit 0", "--raw"],
            timeout=15.0,
            check=False,
        )
        if completed.returncode == 0:
            return
        time.sleep(1.0)
    raise _sandbox_unavailable(
        "Windows Sandbox interactive user session (ExistingLogin) did not become ready.",
        "Ensure the host Windows desktop is unlocked (not on the Win+L lock screen or headless SSH) and retry.",
        details={"stage": "existing_login"},
    )


def _stop_sandbox_instance(wsb_executable: Path, sandbox_id: str) -> None:
    with contextlib.suppress(ApplicationError):
        _run_wsb_command(wsb_executable, ["stop", "--id", sandbox_id, "--raw"], timeout=30.0, check=False)
    completed = _run_wsb_command(wsb_executable, ["list", "--raw"], timeout=15.0, check=True)
    try:
        ids = _environment_ids(json.loads(completed.stdout or ""))
    except (ValueError, KeyError, TypeError) as exc:
        raise _sandbox_unavailable("Windows Sandbox shutdown could not be verified.", "Inspect `wsb list --raw` before retrying.", details={"stage": "stop"}) from exc
    if sandbox_id.casefold() in ids:
        raise _sandbox_unavailable("The disposable Windows Sandbox is still running.", "Close the Sandbox before retrying. FSQ retained staging.", details={"stage": "stop"})


def _is_safe_exception_type_name(exc_name: str) -> bool:
    if not exc_name or len(exc_name) > 128 or exc_name == "Traceback":
        return False
    parts = exc_name.split(".")
    return all(part.isidentifier() for part in parts) and (parts[-1].endswith(("Error", "Exception", "Exit", "Interrupt")) or exc_name in {"KeyboardInterrupt", "SystemExit", "GeneratorExit"})


def extract_safe_stderr_exception_type(stderr_text: str) -> str | None:
    for raw_line in reversed(stderr_text.splitlines()):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(("File ", "Traceback ")):
            continue
        candidate = stripped.split(":", 1)[0].strip()
        if _is_safe_exception_type_name(candidate):
            return candidate
    return None


def _extract_safe_exception_type(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        first_line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    token = first_line.split(":", 1)[0].strip()
    if _is_safe_exception_type_name(token):
        return token
    return None


def _has_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _stream_and_collect_guest_result(
    *,
    staging_dir: Path,
    exec_proc: subprocess.Popen[bytes],
    host_mount_root: Path,
    guest_mount_root: str,
    extra_path_rebases: Sequence[tuple[str, Path]] = (),
    event_callback: Callable[[dict[str, object]], None] | None,
    cancel_check: Callable[[], bool] | None = None,
    cooperative_cancel: bool = False,
    timeout_seconds: float,
) -> tuple[int, dict[str, object] | None, str]:
    done_marker = staging_dir / "done.marker"
    stdout_path = staging_dir / "guest_stdout.jsonl"
    stderr_path = staging_dir / "guest_stderr.log"
    exit_code_path = staging_dir / "exit_code.txt"
    bootstrap_error_path = staging_dir / "bootstrap_error.txt"
    boot_stdout_path = staging_dir / "boot_stdout.log"

    read_offset = 0
    utf8_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending_fragment = ""
    terminal_record: dict[str, object] | None = None
    deadline = time.monotonic() + timeout_seconds
    rebases: tuple[tuple[str, Path], ...] = ((guest_mount_root, host_mount_root), *extra_path_rebases)

    def process_line(line: str) -> None:
        nonlocal terminal_record
        stripped = line.strip()
        if not stripped:
            return
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        rebased: object = parsed
        for guest_prefix, host_target in rebases:
            rebased = _rebase_guest_paths(rebased, guest_mount_root=guest_prefix, host_mount_root=host_target)
        if not isinstance(rebased, dict):
            return
        if rebased.get("type") == "event":
            event_payload = rebased.get("event")
            if event_callback is not None and isinstance(event_payload, dict):
                event_callback(event_payload)
        elif rebased.get("type") in {"result", "error"}:
            terminal_record = rebased

    def drain_lines(*, flush_partial: bool = False) -> None:
        nonlocal read_offset, pending_fragment
        if stdout_path.is_file():
            try:
                with stdout_path.open("rb") as handle:
                    handle.seek(read_offset)
                    chunk = handle.read()
                    read_offset += len(chunk)
            except OSError:
                chunk = b""
            if chunk:
                pending_fragment += utf8_decoder.decode(chunk, final=False)
                lines = pending_fragment.splitlines(keepends=True)
                if lines and not lines[-1].endswith("\n"):
                    pending_fragment = lines.pop()
                else:
                    pending_fragment = ""
                for line in lines:
                    process_line(line)
        if flush_partial:
            pending_fragment += utf8_decoder.decode(b"", final=True)
            if pending_fragment:
                trailing = pending_fragment
                pending_fragment = ""
                process_line(trailing)

    cancel_deadline: float | None = None
    exec_rc: int | None = None

    def request_cancel() -> None:
        nonlocal cancel_deadline
        if cancel_deadline is None:
            (staging_dir / "cancel.marker").touch()
            cancel_deadline = time.monotonic() + 25.0

    while True:
        try:
            if exec_rc is not None or done_marker.is_file() or (cancel_deadline is not None and time.monotonic() >= cancel_deadline):
                drain_lines(flush_partial=True)
                break
            if cancel_deadline is None and cancel_check is not None and cancel_check():
                if not cooperative_cancel:
                    drain_lines(flush_partial=True)
                    return 130, terminal_record, ""
                request_cancel()
            if cancel_deadline is None and time.monotonic() > deadline:
                raise _sandbox_unavailable(
                    "Windows Sandbox guest execution timed out before completion.",
                    "Inspect the Workspace Run artifacts or retry with a narrower goal/Case.",
                    details={"stage": "guest_timeout"},
                )
            drain_lines()
            exec_rc = exec_proc.poll()
            time.sleep(0.5 if exec_rc is not None and not done_marker.is_file() else 0.25)
        except KeyboardInterrupt:
            if not cooperative_cancel:
                raise
            request_cancel()

    if not done_marker.is_file() and (cancel_deadline is None or not exit_code_path.is_file()):
        if cancel_deadline is not None and terminal_record is None:
            return 130, None, ""
        details: dict[str, object] = {
            "stage": "guest_exec",
            "exception_type": "SandboxGuestTerminatedError",
            "has_boot_stdout": _has_nonempty_file(boot_stdout_path),
            "has_guest_stderr": _has_nonempty_file(stderr_path),
        }
        completed_payload = terminal_record.get("result") if terminal_record is not None else None
        if isinstance(completed_payload, dict):
            details.update({key: value for key in ("run_id", "report_path", "status") if isinstance(value := completed_payload.get(key), str)})
        if isinstance(exec_rc, int) and not isinstance(exec_rc, bool):
            details.update(_exit_code_details("exec", exec_rc))
        bootstrap_exc_type = _extract_safe_exception_type(bootstrap_error_path)
        if not bootstrap_exc_type and boot_stdout_path.is_file():
            try:
                bootstrap_exc_type = extract_safe_stderr_exception_type(boot_stdout_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                bootstrap_exc_type = None
        if bootstrap_exc_type:
            details["bootstrap_exception_type"] = bootstrap_exc_type
        if stderr_path.is_file():
            try:
                guest_exc_type = extract_safe_stderr_exception_type(stderr_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                guest_exc_type = None
            if guest_exc_type:
                details["guest_exception_type"] = guest_exc_type
        raise ApplicationError(
            code=ApplicationErrorCode.INTERNAL_ERROR,
            category=ApplicationErrorCategory.INTERNAL,
            message="Windows Sandbox guest execution terminated unexpectedly before producing a completion marker.",
            action="Inspect Workspace Run artifacts and retry.",
            details=details,
        )

    stderr_text = ""
    if stderr_path.is_file():
        try:
            stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            stderr_text = ""

    exit_code = 5
    if exit_code_path.is_file():
        try:
            exit_code = int(exit_code_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            exit_code = 5

    return exit_code, terminal_record, stderr_text


def _rebase_guest_paths(value: object, *, guest_mount_root: str, host_mount_root: Path) -> object:
    if isinstance(value, str):
        return _rebase_path_string(value, guest_mount_root=guest_mount_root, host_mount_root=host_mount_root)
    if isinstance(value, list):
        return [_rebase_guest_paths(item, guest_mount_root=guest_mount_root, host_mount_root=host_mount_root) for item in value]
    if isinstance(value, dict):
        return {k: _rebase_guest_paths(v, guest_mount_root=guest_mount_root, host_mount_root=host_mount_root) for k, v in value.items()}
    return value


def _rebase_path_string(text: str, *, guest_mount_root: str, host_mount_root: Path) -> str:
    host_str = str(host_mount_root)
    guest_norm = guest_mount_root.rstrip("\\/")
    for sep, host_target in (("\\", host_str), ("/", host_str.replace("\\", "/"))):
        prefix = guest_norm.replace("\\", sep)
        low_text = text.casefold()
        low_prefix = prefix.casefold()
        if low_text == low_prefix:
            return host_target
        if low_text.startswith(low_prefix + sep):
            suffix = text[len(prefix) :]
            return host_target + suffix
    return text


def _rebase_embedded_paths_in_text(text: str, *, path_rebases: Sequence[tuple[str, Path]], xml_escape: bool = False) -> str:
    """Rewrite guest mount prefixes in one pass so earlier replacements are never reprocessed."""
    replacements: dict[tuple[str, str], str] = {}
    branches: list[tuple[int, str, str]] = []
    for guest_mount_root, host_mount_root in path_rebases:
        host_str = str(host_mount_root)
        guest_norm = guest_mount_root.rstrip("\\/")
        if not guest_norm:
            continue
        for sep, host_target in (("\\", host_str), ("/", host_str.replace("\\", "/"))):
            prefix = guest_norm.replace("\\", sep)
            key = (prefix.casefold(), sep)
            if key in replacements:
                continue
            replacement = _xml_escape(host_target, {'"': "&quot;", "'": "&apos;"}) if xml_escape else host_target
            replacements[key] = replacement
            branch = re.escape(prefix) + r"(?=$|[" + re.escape(sep) + r"\s\"'<>,;:)\]])"
            branches.append((len(prefix), sep, branch))
    if not branches:
        return text
    # Longest prefix first so more specific guest mounts win over parent prefixes.
    branches.sort(key=lambda item: item[0], reverse=True)
    combined = re.compile("|".join(branch for _, _, branch in branches), re.IGNORECASE)

    def _replace(match: re.Match[str]) -> str:
        matched = match.group(0)
        sep = "/" if "/" in matched and "\\" not in matched else "\\"
        return replacements.get((matched.casefold(), sep)) or replacements.get((matched.casefold(), "/")) or matched

    return combined.sub(_replace, text)


def _copy_rebased_text_artifact(source: Path, destination: Path, *, path_rebases: Sequence[tuple[str, Path]], xml_escape: bool = False) -> None:
    raw = source.read_text(encoding="utf-8", errors="replace")
    rebased = _rebase_embedded_paths_in_text(raw, path_rebases=path_rebases, xml_escape=xml_escape)
    destination.write_text(rebased, encoding="utf-8")


def _is_subpath(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    else:
        return True


def _get_foreground_hwnd() -> int:
    if os.name != "nt":
        return 0
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _send_window_to_bottom_restore_foreground(hwnd: int, saved_fg: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        user32.SetWindowPos(hwnd, _HWND_BOTTOM, 0, 0, 0, 0, _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
        if saved_fg and saved_fg != hwnd:
            user32.SetForegroundWindow(saved_fg)
    except Exception:  # noqa: BLE001, S110
        pass


def _find_sandbox_client_hwnd() -> int:
    if os.name != "nt":
        return 0
    target_pids = _find_sandbox_client_pids()
    if not target_pids:
        return 0
    found_hwnd = 0
    try:
        user32 = ctypes.windll.user32
        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd: int, _lparam: int) -> bool:
            nonlocal found_hwnd
            if not hwnd or not user32.IsWindowVisible(hwnd):
                return True
            pid = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) in target_pids:
                found_hwnd = int(hwnd)
                return False
            return True

        user32.EnumWindows(enum_proc_type(callback), 0)
    except Exception:  # noqa: BLE001
        return 0
    return found_hwnd


def _find_sandbox_client_pids() -> set[int]:
    pids: set[int] = set()
    for image_name in _SANDBOX_CLIENT_PROCESS_NAMES:
        try:
            completed = subprocess.run(  # noqa: S603
                ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],  # noqa: S607
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in (completed.stdout or "").splitlines():
            parts = [part.strip().strip('"') for part in line.split(",")]
            if len(parts) >= 2 and parts[0].casefold() == image_name.casefold() and parts[1].isdigit():
                pids.add(int(parts[1]))
    return pids


__all__ = [
    "SandboxCommandSpec",
    "SandboxExecutionOutcome",
    "_is_windows_preset_id",
    "describe_windows_exit_code",
    "ensure_sandbox_platform_supported",
    "execute_in_windows_sandbox",
    "extract_safe_stderr_exception_type",
]
