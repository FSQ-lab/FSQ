# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock, Thread
from typing import Any

import yaml

from fsq_agent.ai_services import build_quick_test_case_naming_analyzer
from fsq_agent.application import (
    ApplicationError,
    QuickTestContextRequest,
    QuickTestPrepareRequest,
    QuickTestReplayRequest,
    QuickTestSuiteReplayRequest,
    get_quick_test_context,
    prepare_quick_test,
    replay_quick_test,
    replay_quick_test_suite,
)
from fsq_agent.case_dsl import FSQ_CASE_SUFFIX, FsqCaseLoader, is_fsq_case_file
from fsq_agent.config import load_platform_settings, load_project_config
from fsq_agent.execution import publish_recorded_case
from fsq_agent.models import ConfigurationError

from ._cases import build_strict_registry_context
from ._evidence import configured_secret_values, safe_text
from ._execution import ExecutionHandle, PreparedRun, prepare_run, start_execution
from ._readiness import AndroidPreflightError, MacOSPreflightError, diagnosed_readiness
from ._state import RequestNotFoundError, TaskCancelledError

QUICK_TEST_CASES_LIMIT = 500
QUICK_TEST_CASE_MAX_BYTES = 256 * 1024

_MODULE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_SUPPORTED_PLATFORMS = ("windows", "macos", "android", "ios", "web")
_SUPPORTED_SANDBOXES = frozenset({"wsb"})


class QuickTestAPIError(RuntimeError):
    def __init__(self, status: int, code: str, message: str, action: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.action = action
        self.details = details


def _project_root(server) -> Path:
    configured = getattr(server.options, "project_root", None)
    return (configured if configured is not None else Path.cwd()).expanduser().resolve()


def _validate_segment(value: Any, *, kind: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{kind} must be a string.")
    stripped = value.strip()
    if not stripped or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise ValueError(f"{kind} must be non-blank without control characters.")
    if "/" in stripped or "\\" in stripped or "." in stripped:
        raise ValueError(f"{kind} must be a single path segment without separators or dots.")
    pattern = _MODULE_RE if kind == "module" else _SLUG_RE
    if not pattern.fullmatch(stripped) or stripped.casefold() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"{kind} must be lowercase kebab-case ({pattern.pattern}) and not a reserved name.")
    return stripped


def _validate_optional_text(value: Any, *, field_name: str, max_length: int = 2048) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string.")
    stripped = value.strip()
    if not stripped or len(stripped) > max_length or any(ord(ch) < 32 or ord(ch) == 127 for ch in stripped):
        raise ValueError(f"{field_name} must be non-blank without control characters.")
    return stripped


def _validate_optional_sandbox(value: Any, *, platform: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in _SUPPORTED_SANDBOXES:
        raise ValueError("sandbox must be 'wsb'.")
    if platform != "windows":
        raise ValueError("sandbox 'wsb' is supported only for Windows.")
    return value


def _ensure_no_symlink_components(root: Path, relative_parts: tuple[str, ...]) -> None:
    current = root
    for part in relative_parts:
        current = current / part
        if current.is_symlink():
            raise QuickTestAPIError(
                400,
                "invalid_quick_test_path",
                "Symlink paths are not allowed under fsq-tests/.",
                "Use a regular directory and file path inside fsq-tests/.",
            )


def _is_contained_without_symlinks(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return False
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _resolve_quick_test_task(server, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    request_id = body.get("requestId")
    run_id = body.get("runId")
    resolved_request_id: str | None = None
    if isinstance(request_id, str) and request_id.strip():
        resolved_request_id = request_id.strip()
    elif isinstance(run_id, str) and run_id.strip():
        resolved_request_id = server.state.find_request_id_by_run_id(run_id.strip())
    if not resolved_request_id:
        raise QuickTestAPIError(404, "quick_test.run_not_found", "Completed Quick Test run was not found.", "Run a Quick Test first and retry.")
    try:
        snapshot = server.state.snapshot(resolved_request_id)
    except RequestNotFoundError as exc:
        raise QuickTestAPIError(404, "quick_test.run_not_found", "Completed Quick Test run was not found.", "Run a Quick Test first and retry.") from exc
    if snapshot.get("workflow") != "quick-test":
        raise QuickTestAPIError(400, "invalid_quick_test", "The referenced run is not a Quick Test run.", "Select a completed Quick Test run.")
    if not snapshot.get("terminal"):
        raise QuickTestAPIError(409, "run_not_terminal", "Wait for the Quick Test run to finish before saving.", "Wait until the run completes.")
    return resolved_request_id, snapshot


def _read_recording_rejection_reason(run_dir: Path | None) -> str | None:
    if not isinstance(run_dir, Path):
        return None
    manifest = run_dir / "recording.json"
    if manifest.is_symlink() or not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    errors = data.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, str) and item.strip() and not item.startswith("recording."):
                return item.strip()
        for item in errors:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _resolve_passing_recorded_candidate(server, request_id: str, snapshot: dict[str, Any]) -> Path:
    if snapshot.get("status") != "success":
        raise QuickTestAPIError(
            409,
            "quick_test.save_requires_passed",
            "Only a passed Quick Test run can be saved as a Case.",
            "Fix the goal or environment until the Quick Test passes, then save.",
        )
    run_dir = server.state.run_directory(request_id)
    recording_reason = _read_recording_rejection_reason(run_dir)
    if snapshot.get("recordingDraft") is True:
        raise QuickTestAPIError(
            409,
            "quick_test.recording_invalid",
            recording_reason or "The recorded Case is an incomplete draft and cannot be saved.",
            "Run a complete passing Quick Test without absolute coordinate actions to produce a valid recording.",
        )
    if not isinstance(run_dir, Path):
        raise QuickTestAPIError(
            404,
            "quick_test.recording_unavailable",
            recording_reason or "No valid recorded Case was found for this Quick Test run.",
            "Run Quick Test again to capture a recordable trace.",
        )
    resolved_run_dir = run_dir.resolve()
    candidate = resolved_run_dir / f"recorded{FSQ_CASE_SUFFIX}"
    if candidate.is_symlink() or not candidate.is_file():
        raise QuickTestAPIError(
            409 if recording_reason else 404,
            "quick_test.recording_invalid" if recording_reason else "quick_test.recording_unavailable",
            recording_reason or "No valid recorded Case was found for this Quick Test run.",
            "Run Quick Test again using locator-based actions to capture a recordable trace.",
        )
    resolved_candidate = candidate.resolve()
    if not resolved_candidate.is_relative_to(resolved_run_dir):
        raise QuickTestAPIError(400, "invalid_quick_test_path", "Recorded Case path escapes the run directory.", "Inspect the run artifacts.")
    return resolved_candidate


def _candidate_step_summaries(candidate_path: Path) -> list[str]:
    try:
        parsed = FsqCaseLoader().load_case(candidate_path)
    except Exception:  # noqa: BLE001 -- best-effort summaries only.
        return []
    summaries: list[str] = []
    for command in parsed.commands[:24]:
        if isinstance(command, str):
            summaries.append(command[:120])
        elif isinstance(command, dict) and command:
            name = next(iter(command.keys()))
            summaries.append(str(name)[:120])
    return summaries


def _is_portable_project_app_value(raw_app: str, project_root: Path) -> bool:
    if raw_app.startswith(("~", "\\\\")):
        return False
    if PurePosixPath(raw_app).is_absolute():
        return False
    win = PureWindowsPath(raw_app)
    if win.is_absolute() or bool(win.drive):
        return False
    if ".." in PurePosixPath(raw_app.replace("\\", "/")).parts:
        return False
    if "/" in raw_app or "\\" in raw_app or raw_app.startswith("."):
        candidate = (project_root / raw_app.replace("\\", "/")).resolve(strict=False)
        return candidate.is_relative_to(project_root.resolve())
    return True


def _update_minimal_project_config(
    *,
    project_root: Path,
    platform: str,
    app: str | None,
    sandbox: str | None,
) -> bool:
    if platform == "web":
        return False
    portable_app = app if (app is not None and _is_portable_project_app_value(app, project_root)) else None
    effective_sandbox = sandbox if (sandbox is not None and platform == "windows") else None
    if portable_app is None and effective_sandbox is None:
        return False

    config_path = project_root / "fsq.yaml"
    if config_path.is_symlink():
        raise QuickTestAPIError(400, "invalid_quick_test_path", "fsq.yaml must not be a symlink.", "Replace the symlink with a regular fsq.yaml file.")
    existing_data: dict[str, Any] = {}
    if config_path.is_file():
        try:
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise QuickTestAPIError(400, "config.invalid_project_config", "Existing fsq.yaml could not be parsed.", "Fix fsq.yaml before updating defaults.") from exc
        if loaded is not None:
            if not isinstance(loaded, dict):
                raise QuickTestAPIError(400, "config.invalid_project_config", "Existing fsq.yaml must be a YAML mapping.", "Fix fsq.yaml before updating defaults.")
            existing_data = dict(loaded)

    platform_entry = dict(existing_data.get(platform) or {}) if isinstance(existing_data.get(platform), dict) else {}
    if portable_app is not None:
        platform_entry["app"] = portable_app
    if effective_sandbox is not None:
        platform_entry["sandbox"] = effective_sandbox
    if not platform_entry:
        return False
    existing_data[platform] = platform_entry

    rendered = yaml.safe_dump(existing_data, sort_keys=False, allow_unicode=True)
    # Validate the candidate fsq.yaml in an isolated temporary directory BEFORE mutating project_root/fsq.yaml.
    with tempfile.TemporaryDirectory(prefix=".fsq-yaml-validate-") as validate_dir:
        (Path(validate_dir) / "fsq.yaml").write_text(rendered, encoding="utf-8", newline="\n")
        try:
            load_project_config(Path(validate_dir))
        except ConfigurationError as exc:
            raise QuickTestAPIError(400, "config.invalid_project_config", str(exc), "Check fsq.yaml values and retry.") from exc

    fd, tmp_name = tempfile.mkstemp(prefix=".fsq-yaml-", suffix=".tmp", dir=str(project_root))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(config_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return True

def context(query, user_root):
    if set(query) - {"platform", "targetId", "sandbox"} or "platform" not in query or any(not isinstance(values, list) or len(values) != 1 for values in query.values()):
        raise ValueError("Invalid Quick Test context query.")
    request = QuickTestContextRequest(
        platform=query["platform"][0],
        target_id=query.get("targetId", [None])[0],
        sandbox=query.get("sandbox", [None])[0],
        user_config_root=user_root,
    )
    result = get_quick_test_context(request)
    return {
        "platform": result.platform,
        "targetId": result.target_id,
        "canStart": result.can_start,
        "choices": [choice.model_dump(mode="json", exclude_none=True) for choice in result.choices],
        "checks": [check.model_dump(mode="json") for check in result.checks],
        "diagnostics": diagnosed_readiness(result.diagnosis, workspace_name=None, include_context=True) if result.diagnosis is not None else None,
    }


def start(server, body):
    if not isinstance(body, dict) or set(body) - {"platform", "goal", "targetId", "app", "sandbox"}:
        raise ValueError("Invalid Quick Test fields.")
    platform = body.get("platform")
    app = _validate_optional_text(body.get("app"), field_name="app")
    sandbox = _validate_optional_sandbox(body.get("sandbox"), platform=platform if isinstance(platform, str) else "")
    project_root = _project_root(server)
    request = QuickTestPrepareRequest(
        platform=platform,
        goal=body.get("goal"),
        target_id=body.get("targetId"),
        app=app,
        project_directory=project_root,
        user_config_root=server.options.user_config_root,
    )
    # Reject even a null desktop override: it is not an applicable input field.
    if request.platform in {"windows", "macos"} and "targetId" in body:
        raise ValueError("Desktop targetId is not accepted.")
    # Before local signing validation, do not publish iOS goal text through snapshots or SSE.
    source: dict[str, Any] = {} if request.platform == "ios" else {"goal": request.goal}
    if app is not None:
        source["app"] = app
    if sandbox is not None:
        source["sandbox"] = sandbox
    request_id = server.state.reserve(workspace_name=None, platform=request.platform, target_id=request.target_id, mode="explore", source=source, workflow="quick-test")
    handle = ExecutionHandle(request_id=request_id)
    thread = Thread(target=_prepare, args=(server, request_id, request, sandbox), name=f"fsq-quick-test-{request_id}", daemon=True)
    handle.thread = thread
    server._handles[request_id] = handle
    try:
        thread.start()
    except Exception:  # noqa: BLE001 -- retain accepted request even if the worker cannot start.
        server.state.finish(
            request_id,
            status="error",
            summary="Quick Test preparation could not start.",
            error={"code": "quick_test.preparation_failed", "message": "Quick Test preparation could not start.", "action": "Restart the service and try a new request."},
        )
    return {"requestId": request_id}


def suggest_case_name(server, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"runId", "requestId"} or not (body.get("runId") or body.get("requestId")):
        raise QuickTestAPIError(400, "invalid_quick_test", "Provide runId or requestId for Case name suggestion.", "Select a completed passing Quick Test run.")
    request_id, snapshot = _resolve_quick_test_task(server, body)
    candidate_path = _resolve_passing_recorded_candidate(server, request_id, snapshot)
    platform = str(snapshot.get("platform") or "")
    goal = str((snapshot.get("source") or {}).get("goal") or "")
    try:
        settings = load_platform_settings(platform, user_config_root=server.options.user_config_root)
        suggestion = build_quick_test_case_naming_analyzer(settings).suggest(
            platform=platform,
            goal=goal,
            step_summaries=_candidate_step_summaries(candidate_path),
        )
        module = _validate_segment(suggestion.module, kind="module")
        slug = _validate_segment(suggestion.slug, kind="slug")
        rel_path = f"fsq-tests/{platform}/{module}/{slug}{FSQ_CASE_SUFFIX}"
    except Exception:  # noqa: BLE001 -- non-blocking degradation allows immediate manual input.
        return {
            "suggested": False,
            "module": "",
            "slug": "",
            "path": "",
            "reason": "Automatic naming is unavailable; enter a module and case name manually.",
        }
    else:
        return {
            "suggested": True,
            "module": module,
            "slug": slug,
            "path": rel_path,
            "title": suggestion.title,
        }

def save_case(server, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"runId", "requestId", "module", "slug", "updateProjectConfig"}:
        raise QuickTestAPIError(400, "invalid_quick_test", "Invalid Save Case request fields.", "Provide runId, module, slug, and optional updateProjectConfig.")
    if "updateProjectConfig" in body and not isinstance(body["updateProjectConfig"], bool):
        raise QuickTestAPIError(400, "invalid_quick_test", "updateProjectConfig must be a boolean.", "Correct the request and retry.")
    try:
        module = _validate_segment(body.get("module"), kind="module")
        slug = _validate_segment(body.get("slug"), kind="slug")
    except (TypeError, ValueError) as exc:
        raise QuickTestAPIError(400, "invalid_quick_test_name", str(exc), "Use lowercase letters, digits, and hyphens for module and case name.") from exc

    request_id, snapshot = _resolve_quick_test_task(server, body)
    candidate_path = _resolve_passing_recorded_candidate(server, request_id, snapshot)
    platform = str(snapshot.get("platform") or "")
    project_root = _project_root(server)
    _ensure_no_symlink_components(project_root, ("fsq-tests", platform, module, f"{slug}{FSQ_CASE_SUFFIX}"))

    dest_dir = (project_root / "fsq-tests" / platform / module).resolve(strict=False)
    if not dest_dir.is_relative_to(project_root):
        raise QuickTestAPIError(400, "invalid_quick_test_path", "Save destination escapes the project root.", "Use a valid module and case name.")

    try:
        published_path, outcome = publish_recorded_case(
            candidate_path=candidate_path,
            destination_directory=dest_dir,
            platform=platform,
            case_name=slug,
        )
    except ConfigurationError as exc:
        raise QuickTestAPIError(400, "case.invalid", str(exc), "Inspect the recorded Case and retry.") from exc
    except OSError as exc:
        raise QuickTestAPIError(503, "case.publication_failed", "Unable to write Case file to disk.", "Check directory permissions and retry.") from exc

    if outcome == "conflict":
        raise QuickTestAPIError(
            409,
            "case.publication_conflict",
            f"A different Case already exists at fsq-tests/{platform}/{module}/{slug}{FSQ_CASE_SUFFIX}.",
            "Choose a different module or case name to avoid overwriting.",
        )
    if published_path is None:
        raise QuickTestAPIError(503, "case.publication_failed", "Unable to save Case.", "Retry saving the Case.")

    relative_path = published_path.resolve().relative_to(project_root).as_posix()
    project_config_updated = False
    if body.get("updateProjectConfig") is True:
        source = snapshot.get("source") or {}
        app_value = source.get("app") if isinstance(source.get("app"), str) else None
        if app_value is None and isinstance(snapshot.get("application"), str):
            candidate_app = snapshot["application"].strip()
            if _is_portable_project_app_value(candidate_app, project_root):
                app_value = candidate_app
        sandbox_value = source.get("sandbox") if isinstance(source.get("sandbox"), str) else None
        project_config_updated = _update_minimal_project_config(
            project_root=project_root,
            platform=platform,
            app=app_value,
            sandbox=sandbox_value,
        )

    return {
        "status": outcome,
        "path": relative_path,
        "module": module,
        "slug": slug,
        "platform": platform,
        "projectConfigUpdated": project_config_updated,
        "message": f"{'Already saved' if outcome == 'unchanged' else 'Saved Case'} to {relative_path}.",
    }


def list_project_cases(server, query: dict[str, list[str]]) -> dict[str, Any]:
    if set(query) - {"platform"} or any(not isinstance(values, list) or len(values) != 1 for values in query.values()):
        raise ValueError("Invalid Quick Test cases query.")
    platform_filter = query.get("platform", [None])[0]
    if platform_filter is not None and platform_filter not in _SUPPORTED_PLATFORMS:
        raise ValueError("Unsupported platform filter.")

    project_root = _project_root(server)
    tests_root = project_root / "fsq-tests"
    if tests_root.is_symlink():
        raise QuickTestAPIError(400, "invalid_quick_test_path", "fsq-tests/ must not be a symlink.", "Use a regular fsq-tests/ directory.")
    if not tests_root.is_dir():
        return {"root": "fsq-tests", "cases": [], "groups": [], "truncated": False}

    resolved_root = tests_root.resolve()
    candidates: list[Path] = []
    for current_dir, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        current_path = Path(current_dir)
        # Skip symlinked subdirectories deterministically.
        dirnames[:] = sorted(name for name in dirnames if not (current_path / name).is_symlink())
        for filename in sorted(filenames):
            file_path = current_path / filename
            if file_path.is_symlink() or not file_path.is_file() or not is_fsq_case_file(file_path):
                continue
            if not _is_contained_without_symlinks(file_path, resolved_root):
                continue
            candidates.append(file_path)

    candidates.sort(key=lambda path: path.relative_to(resolved_root).as_posix().casefold())
    truncated = len(candidates) > QUICK_TEST_CASES_LIMIT
    loader = FsqCaseLoader()
    registry_cache: dict[str, tuple[Any, Any, frozenset[str]]] = {}
    items: list[dict[str, Any]] = []

    for file_path in candidates[:QUICK_TEST_CASES_LIMIT]:
        rel_under_tests = file_path.relative_to(resolved_root)
        rel_posix = f"fsq-tests/{rel_under_tests.as_posix()}"
        parts = rel_under_tests.parts
        inferred_platform = parts[0] if len(parts) >= 2 and parts[0] in _SUPPORTED_PLATFORMS else None
        inferred_module = parts[1] if len(parts) >= 3 else (parts[0] if len(parts) == 2 and inferred_platform is None else "default")
        slug = file_path.name[: -len(FSQ_CASE_SUFFIX)]
        if platform_filter is not None and inferred_platform is not None and inferred_platform != platform_filter:
            continue

        try:
            size_bytes = file_path.stat().st_size
        except OSError:
            continue
        if size_bytes > QUICK_TEST_CASE_MAX_BYTES:
            items.append(
                {
                    "path": rel_posix,
                    "platform": inferred_platform,
                    "module": inferred_module,
                    "slug": slug,
                    "name": file_path.name,
                    "description": None,
                    "appId": None,
                    "commandCount": 0,
                    "requiresAiAssertion": False,
                    "validationStatus": "invalid",
                    "selectable": False,
                    "diagnostics": [f"Case file exceeds maximum preview size ({QUICK_TEST_CASE_MAX_BYTES} bytes)."],
                    "yamlPreview": None,
                }
            )
            continue

        try:
            raw_text = file_path.read_text(encoding="utf-8")
            parsed = loader.load_case(file_path)
            case_platform = parsed.config.platform
            if platform_filter is not None and case_platform != platform_filter:
                continue
            if case_platform not in registry_cache:
                registry_cache[case_platform] = build_strict_registry_context(case_platform)
            _, snapshot, assertion_names = registry_cache[case_platform]
            from fsq_agent._capability_bootstrap import steps_require_provider
            from fsq_agent.case_dsl import FsqExecutableStepAdapter

            steps = FsqExecutableStepAdapter(registry_snapshot=snapshot).to_executable_steps(parsed)
            items.append(
                {
                    "path": rel_posix,
                    "platform": case_platform,
                    "module": inferred_module,
                    "slug": slug,
                    "name": parsed.config.name,
                    "description": parsed.config.description,
                    "appId": parsed.config.app_id,
                    "commandCount": len(steps),
                    "requiresAiAssertion": steps_require_provider(steps, snapshot, assertion_names),
                    "validationStatus": "validated",
                    "selectable": True,
                    "diagnostics": [],
                    "yamlPreview": raw_text,
                }
            )
        except Exception as exc:  # noqa: BLE001 -- isolate individual malformed cases.
            if platform_filter is not None and inferred_platform != platform_filter:
                continue
            items.append(
                {
                    "path": rel_posix,
                    "platform": inferred_platform,
                    "module": inferred_module,
                    "slug": slug,
                    "name": file_path.name,
                    "description": None,
                    "appId": None,
                    "commandCount": 0,
                    "requiresAiAssertion": False,
                    "validationStatus": "invalid",
                    "selectable": False,
                    "diagnostics": [safe_text(str(exc), secret_values=())],
                    "yamlPreview": None,
                }
            )

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in items:
        key = (str(item.get("platform") or "unknown"), str(item.get("module") or "default"))
        grouped.setdefault(key, []).append(item)
    groups = [
        {"platform": platform_key, "module": module_key, "cases": group_items}
        for (platform_key, module_key), group_items in sorted(grouped.items(), key=lambda pair: (pair[0][0], pair[0][1]))
    ]
    return {"root": "fsq-tests", "cases": items, "groups": groups, "truncated": truncated}


def start_replay(server, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"casePath", "app", "device", "sandbox", "baselineRunId", "baselineDurationMs"}:
        raise QuickTestAPIError(400, "invalid_quick_test", "Invalid Quick Test replay fields.", "Provide casePath and optional app, device, or sandbox.")
    raw_case_path = _validate_optional_text(body.get("casePath"), field_name="casePath")
    if not raw_case_path:
        raise QuickTestAPIError(400, "invalid_quick_test", "casePath is required for Quick Test replay.", "Select a Case under fsq-tests/.")
    normalized_rel = raw_case_path.replace("\\", "/").strip()
    if (
        normalized_rel.startswith(("/", "~"))
        or PurePosixPath(normalized_rel).is_absolute()
        or PureWindowsPath(raw_case_path).is_absolute()
        or bool(PureWindowsPath(raw_case_path).drive)
        or ".." in PurePosixPath(normalized_rel).parts
    ):
        raise QuickTestAPIError(400, "invalid_quick_test_path", "casePath must be a contained relative path under fsq-tests/.", "Select a Case from fsq-tests/.")

    project_root = _project_root(server)
    tests_root = project_root / "fsq-tests"
    if tests_root.is_symlink() or not tests_root.is_dir():
        raise QuickTestAPIError(404, "case.not_found", "No fsq-tests/ directory exists in this project.", "Save a Case first.")

    candidate = project_root / normalized_rel
    if not _is_contained_without_symlinks(candidate, tests_root) or not candidate.is_file() or not is_fsq_case_file(candidate):
        raise QuickTestAPIError(400, "invalid_quick_test_path", "casePath must identify a regular *.fsq.yaml file inside fsq-tests/.", "Select a valid Case under fsq-tests/.")

    try:
        case_yaml = candidate.read_text(encoding="utf-8")
        parsed_case = FsqCaseLoader().load_case(candidate)
    except Exception as exc:
        raise QuickTestAPIError(400, "case.invalid", safe_text(str(exc), secret_values=()), "Fix the Case YAML and retry.") from exc

    platform = parsed_case.config.platform
    try:
        app = _validate_optional_text(body.get("app"), field_name="app")
        device = _validate_optional_text(body.get("device"), field_name="device")
        sandbox = _validate_optional_sandbox(body.get("sandbox"), platform=platform)
    except ValueError as exc:
        raise QuickTestAPIError(400, "invalid_quick_test", str(exc), "Correct the replay override options and retry.") from exc

    baseline_run_id = _validate_optional_text(body.get("baselineRunId"), field_name="baselineRunId", max_length=256) if body.get("baselineRunId") is not None else None
    baseline_duration_ms = body.get("baselineDurationMs")
    if baseline_duration_ms is not None and (isinstance(baseline_duration_ms, bool) or not isinstance(baseline_duration_ms, int) or baseline_duration_ms < 0):
        raise QuickTestAPIError(400, "invalid_quick_test", "baselineDurationMs must be a non-negative integer.", "Correct the request and retry.")

    source: dict[str, Any] = {
        "casePath": normalized_rel,
        "caseName": parsed_case.config.name,
        "caseYaml": case_yaml,
    }
    if app is not None:
        source["app"] = app
    if sandbox is not None:
        source["sandbox"] = sandbox
    if baseline_run_id is not None:
        source["baselineRunId"] = baseline_run_id
    if baseline_duration_ms is not None:
        source["baselineDurationMs"] = baseline_duration_ms

    request_id = server.state.reserve(
        workspace_name="quick-test",
        platform=platform,
        target_id=device,
        mode="strict",
        source=source,
        workflow="quick-test",
    )
    replay_request = QuickTestReplayRequest(
        case_path=candidate,
        current_directory=project_root,
        app=app,
        device=device,
        user_config_root=server.options.user_config_root,
    )
    handle = ExecutionHandle(request_id=request_id)
    thread = Thread(
        target=_run_quick_test_replay,
        args=(server, request_id, replay_request, case_yaml, baseline_run_id, baseline_duration_ms, sandbox),
        name=f"fsq-quick-test-replay-{request_id}",
        daemon=True,
    )
    handle.thread = thread
    server._handles[request_id] = handle
    try:
        thread.start()
    except Exception:  # noqa: BLE001
        server.state.finish(
            request_id,
            status="error",
            summary="Quick Test replay could not start.",
            error={"code": "quick_test.replay_failed", "message": "Quick Test replay could not start.", "action": "Restart the service and try again."},
        )
    return {"requestId": request_id}


def _run_quick_test_replay(
    server,
    request_id: str,
    replay_request: QuickTestReplayRequest,
    case_yaml: str,
    baseline_run_id: str | None,
    baseline_duration_ms: int | None,
    sandbox: str | None = None,
) -> None:
    state = server.state
    try:
        state.raise_if_cancelled(request_id)
        if sandbox == "wsb":
            from fsq_agent.adapters.cli._windows_sandbox import SandboxCommandSpec, execute_in_windows_sandbox

            state.transition(request_id, "running", summary="Running zero-Workspace strict replay in Windows Sandbox.")
            state.add_event(request_id, {"phase": "running", "label": "Windows Sandbox", "level": "info", "message": f"Replaying {replay_request.case_path.name} inside Windows Sandbox (wsb)."})
            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="quick_test_replay",
                    current_directory=replay_request.current_directory,
                    output_format="jsonl",
                    non_interactive=True,
                    case_path=replay_request.case_path,
                    app=replay_request.app,
                    user_config_root=replay_request.user_config_root,
                ),
                event_callback=lambda event: state.add_event(request_id, event) if isinstance(event, dict) else None,
            )
            state.raise_if_cancelled(request_id)
            payload = outcome.terminal_record if isinstance(outcome.terminal_record, dict) else {}
            status = str(payload.get("status") or ("success" if outcome.exit_code == 0 else "failed"))
            if status not in {"success", "failed", "inconclusive", "cancelled", "error"}:
                status = "success" if outcome.exit_code == 0 else "error"
            run_id = payload.get("run_id") if isinstance(payload.get("run_id"), str) else None
            duration_ms = payload.get("duration_ms") if isinstance(payload.get("duration_ms"), int) else None
            summary = safe_text(str(payload.get("summary") or ("Windows Sandbox strict replay completed." if status == "success" else "Windows Sandbox strict replay failed.")), secret_values=())
            if run_id:
                state.bind_run(request_id, run_id, None)
            result_payload: dict[str, Any] = {
                "status": status,
                "caseYaml": case_yaml,
                "sandbox": "wsb",
            }
            if duration_ms is not None:
                result_payload["durationMs"] = duration_ms
            if baseline_run_id is not None:
                result_payload["baselineRunId"] = baseline_run_id
            if baseline_duration_ms is not None:
                result_payload["baselineDurationMs"] = baseline_duration_ms
            state.finish(request_id, status=status, summary=summary, result=result_payload, report_available=False)
            return
        state.transition(request_id, "running", summary="Running zero-Workspace strict replay.")
        state.add_event(request_id, {"phase": "running", "label": "Strict replay", "level": "info", "message": f"Replaying {replay_request.case_path.name}."})
        result = replay_quick_test(
            replay_request,
            visual_assertion_policy_resolver=server.options.visual_assertion_policy_resolver,
        )
        state.raise_if_cancelled(request_id)
        run_dir = result.report_path.parent if result.report_path is not None else (result.execution_result_path.parent if result.execution_result_path is not None else None)
        state.bind_run(request_id, result.run_id, run_dir)
        state.transition(request_id, "finalizing", summary="Finalizing strict replay evidence and report.")
        for warning in result.warnings:
            state.add_event(request_id, {"phase": "finalizing", "label": "Strict replay", "level": "warning", "message": safe_text(warning, secret_values=())})
        result_payload: dict[str, Any] = {
            "status": result.status,
            "durationMs": result.duration_ms,
            "caseYaml": case_yaml,
            "resolvedTarget": result.resolved_target,
        }
        if baseline_run_id is not None:
            result_payload["baselineRunId"] = baseline_run_id
        if baseline_duration_ms is not None:
            result_payload["baselineDurationMs"] = baseline_duration_ms
        state.finish(
            request_id,
            status=result.status,
            summary=safe_text(result.summary, secret_values=()),
            result=result_payload,
            report_available=result.report_path is not None and result.report_path.is_file(),
        )
    except TaskCancelledError:
        state.finish(request_id, status="cancelled", summary="Quick Test replay cancelled.")
    except ApplicationError as exc:
        facts: dict[str, Any] = {"code": exc.code.value, "message": exc.message, "action": exc.action or ""}
        if exc.details:
            facts["details"] = exc.details
        state.finish(request_id, status="error", summary=facts["message"], error=facts)
    except Exception as exc:  # noqa: BLE001
        state.finish(
            request_id,
            status="error",
            summary=safe_text(str(exc), secret_values=()) or "Quick Test replay failed.",
            error={"code": "quick_test.replay_failed", "message": "Quick Test replay failed.", "action": "Inspect the Case and target configuration, then retry."},
        )


def _batch_registry(server) -> tuple[Lock, dict[str, dict[str, Any]]]:
    lock = getattr(server, "_quick_test_batch_lock", None)
    store = getattr(server, "_quick_test_batches", None)
    if lock is None or store is None:
        lock = Lock()
        store = {}
        server._quick_test_batch_lock = lock
        server._quick_test_batches = store
    return lock, store


def _resolve_batch_case_paths(project_root: Path, raw_paths: Any) -> list[tuple[str, Path, str, str]]:
    if not isinstance(raw_paths, list) or not raw_paths or len(raw_paths) > QUICK_TEST_CASES_LIMIT:
        raise ValueError("casePaths must be a non-empty list of fsq-tests/ paths.")
    cases_root = project_root / "fsq-tests"
    resolved_items: list[tuple[str, Path, str, str]] = []
    seen: set[str] = set()
    loader = FsqCaseLoader()
    platforms: set[str] = set()
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Each casePath must be a non-empty string.")
        rel_norm = raw.strip().replace("\\", "/")
        rel_parts = tuple(part for part in PurePosixPath(rel_norm).parts if part not in {"", "."})
        if not rel_parts or any(part == ".." for part in rel_parts) or rel_parts[0] != "fsq-tests":
            raise QuickTestAPIError(
                400,
                "invalid_quick_test_path",
                "Batch replay casePaths must stay within fsq-tests/.",
                "Select Cases saved under fsq-tests/ and retry.",
            )
        _ensure_no_symlink_components(project_root, rel_parts)
        candidate = (project_root / Path(*rel_parts)).resolve()
        if not _is_contained_without_symlinks(candidate, cases_root) or not candidate.is_file() or not is_fsq_case_file(candidate):
            raise QuickTestAPIError(
                404,
                "case.not_found",
                f"Case not found under fsq-tests/: {rel_norm}",
                "Refresh the Cases list and retry.",
            )
        rel_display = candidate.relative_to(project_root).as_posix()
        if rel_display in seen:
            continue
        seen.add(rel_display)
        try:
            parsed = loader.load_case(candidate)
        except Exception as exc:
            raise QuickTestAPIError(
                400,
                "case.invalid",
                f"Case is invalid: {rel_display}",
                "Run `fsq case format` to inspect validation diagnostics.",
            ) from exc
        platform = parsed.config.platform
        if platform not in _SUPPORTED_PLATFORMS:
            raise QuickTestAPIError(
                400,
                "case.invalid",
                f"Case {rel_display} has unsupported platform '{platform}'.",
                "Select Cases with a supported platform.",
            )
        platforms.add(platform)
        case_name = (parsed.config.name or "").strip() or candidate.stem.removesuffix(".fsq")
        resolved_items.append((rel_display, candidate, platform, case_name))
    if len(platforms) > 1:
        raise QuickTestAPIError(
            400,
            "quick_test.platform_required",
            f"Selected Cases span multiple platforms ({', '.join(sorted(platforms))}).",
            "Select Cases from a single platform before starting a batch replay.",
            details={"platforms": sorted(platforms)},
        )
    return resolved_items


def _batch_snapshot(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "batchId": record["batchId"],
        "platform": record["platform"],
        "status": record["status"],
        "terminal": record["terminal"],
        "cancelRequested": record["cancelRequested"],
        "failFast": record["failFast"],
        "sandbox": record["sandbox"],
        "total": record["total"],
        "completed": record["completed"],
        "passed": record["passed"],
        "failed": record["failed"],
        "inconclusive": record["inconclusive"],
        "error": record["errorCount"],
        "skipped": record["skipped"],
        "durationMs": record["durationMs"],
        "startedAt": record["startedAt"],
        "completedAt": record["completedAt"],
        "currentCasePath": record["currentCasePath"],
        "currentIndex": record["currentIndex"],
        "suiteId": record["suiteId"],
        "suiteResultPath": record["suiteResultPath"],
        "summary": record["summary"],
        "cases": list(record["cases"]),
        "warnings": list(record["warnings"]),
        "errorDetail": record["errorDetail"],
    }


def _diagnosis_summary_from_obj(diagnosis: Any) -> str | None:
    if diagnosis is None:
        return None
    raw = getattr(diagnosis, "summary", None)
    if raw is None and isinstance(diagnosis, dict):
        raw = diagnosis.get("summary")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return safe_text(raw, secret_values=())


def start_replay_batch(server, body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"casePaths", "app", "device", "sandbox", "failFast"}:
        raise ValueError("Invalid batch replay fields.")
    project_root = _project_root(server)
    resolved_items = _resolve_batch_case_paths(project_root, body.get("casePaths"))
    platform = resolved_items[0][2]
    app = _validate_optional_text(body.get("app"), field_name="app")
    device = _validate_optional_text(body.get("device"), field_name="device", max_length=256)
    sandbox = _validate_optional_sandbox(body.get("sandbox"), platform=platform)
    fail_fast_raw = body.get("failFast", False)
    if not isinstance(fail_fast_raw, bool):
        raise TypeError("failFast must be a boolean.")

    from ._state import BusyError

    try:
        request_id = server.state.reserve(
            workspace_name=None,
            platform=platform,
            target_id=device,
            mode="strict",
            source={
                "kind": "quick-test-replay-batch",
                "casePaths": [rel for rel, _abs, _plat, _name in resolved_items],
                "failFast": fail_fast_raw,
                "sandbox": sandbox,
            },
            workflow="quick-test",
        )
    except BusyError as exc:
        raise QuickTestAPIError(
            409,
            "busy",
            "Another Control Plane task or batch replay is already running.",
            "Wait for the active task to finish or cancel it.",
        ) from exc

    batch_id = request_id
    lock, store = _batch_registry(server)
    with lock:
        initial_cases = [
            {
                "casePath": rel_path,
                "caseName": case_name,
                "caseId": abs_path.stem.removesuffix(".fsq"),
                "platform": item_platform,
                "status": "pending",
                "runId": None,
                "reportPath": None,
                "durationMs": None,
                "diagnosisSummary": None,
                "errorMessage": None,
                "warnings": [],
            }
            for rel_path, abs_path, item_platform, case_name in resolved_items
        ]
        record: dict[str, Any] = {
            "batchId": batch_id,
            "platform": platform,
            "status": "running",
            "terminal": False,
            "cancelRequested": False,
            "failFast": fail_fast_raw,
            "sandbox": sandbox,
            "total": len(resolved_items),
            "completed": 0,
            "passed": 0,
            "failed": 0,
            "inconclusive": 0,
            "errorCount": 0,
            "skipped": 0,
            "durationMs": None,
            "startedAt": datetime.now(UTC).isoformat(),
            "completedAt": None,
            "currentCasePath": None,
            "currentIndex": None,
            "suiteId": None,
            "suiteResultPath": None,
            "summary": f"Running batch replay ({len(resolved_items)} case{'s' if len(resolved_items) != 1 else ''}).",
            "cases": initial_cases,
            "warnings": [],
            "errorDetail": None,
        }
        store[batch_id] = record
        snapshot = _batch_snapshot(record)

    class _BatchCancelHandle:
        def cancel(self) -> None:
            cancel_replay_batch(server, batch_id)

    server._handles[request_id] = _BatchCancelHandle()
    server.state.transition(request_id, "running", summary=record["summary"])

    thread = Thread(
        target=_run_quick_test_replay_batch,
        args=(server, batch_id, project_root, resolved_items, platform, app, device, sandbox, fail_fast_raw),
        name=f"fsq-qt-batch-{batch_id}",
        daemon=True,
    )
    thread.start()
    return snapshot


def get_replay_batch(server, batch_id: str) -> dict[str, Any]:
    lock, store = _batch_registry(server)
    with lock:
        record = store.get(batch_id)
        if record is None:
            raise QuickTestAPIError(404, "batch_not_found", f"Quick Test batch replay '{batch_id}' was not found.", "Start a new batch replay from the Cases view.")
        return _batch_snapshot(record)


def cancel_replay_batch(server, batch_id: str) -> dict[str, Any]:
    lock, store = _batch_registry(server)
    with lock:
        record = store.get(batch_id)
        if record is None:
            raise QuickTestAPIError(404, "batch_not_found", f"Quick Test batch replay '{batch_id}' was not found.", "Start a new batch replay from the Cases view.")
        if not record["terminal"]:
            record["cancelRequested"] = True
            record["summary"] = "Cancellation requested; stopping after current Case."
        snapshot = _batch_snapshot(record)
    try:
        server.state.request_cancel(batch_id)
    except Exception:  # noqa: BLE001, S110
        pass
    return snapshot

def _run_quick_test_replay_batch(
    server,
    batch_id: str,
    project_root: Path,
    resolved_items: list[tuple[str, Path, str, str]],
    platform: str,
    app: str | None,
    device: str | None,
    sandbox: str | None,
    fail_fast: bool,
) -> None:
    lock, store = _batch_registry(server)
    path_by_resolved = {str(abs_path.resolve()): idx for idx, (_rel, abs_path, _plat, _name) in enumerate(resolved_items)}

    def _is_cancelled() -> bool:
        with lock:
            rec = store.get(batch_id)
            if rec and rec["cancelRequested"]:
                return True
        try:
            return bool(server.state.is_cancel_requested(batch_id))
        except Exception:  # noqa: BLE001
            return False

    def _finish_state(status: str, summary: str, error_detail: dict[str, Any] | None = None) -> None:
        server._handles.pop(batch_id, None)
        state_status = status if status in {"success", "failed", "inconclusive", "cancelled", "error"} else "error"
        try:
            server.state.finish(batch_id, status=state_status, summary=summary, error=error_detail)
        except Exception:  # noqa: BLE001, S110
            pass

    def _on_event(event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        phase = event.get("phase")
        with lock:
            rec = store.get(batch_id)
            if rec is None:
                return
            if event.get("suite_id") and not rec["suiteId"]:
                rec["suiteId"] = str(event.get("suite_id"))
            if phase in {"suite_case_started", "case_started"}:
                case_path_raw = str(event.get("case_path") or "")
                idx = path_by_resolved.get(case_path_raw)
                if idx is not None:
                    rec["currentCasePath"] = rec["cases"][idx]["casePath"]
                    rec["currentIndex"] = idx + 1
                    rec["cases"][idx] = {**rec["cases"][idx], "status": "running"}
            elif phase in {"suite_case_completed", "case_completed"}:
                case_path_raw = str(event.get("case_path") or "")
                idx = path_by_resolved.get(case_path_raw)
                status = str(event.get("status") or "error")
                if idx is not None:
                    rec["cases"][idx] = {
                        **rec["cases"][idx],
                        "status": status,
                        "runId": event.get("run_id"),
                        "durationMs": event.get("duration_ms"),
                    }
                    rec["completed"] = sum(1 for item in rec["cases"] if item["status"] not in {"pending", "running"})
                    rec["passed"] = sum(1 for item in rec["cases"] if item["status"] == "success")
                    rec["failed"] = sum(1 for item in rec["cases"] if item["status"] == "failed")
                    rec["inconclusive"] = sum(1 for item in rec["cases"] if item["status"] == "inconclusive")
                    rec["errorCount"] = sum(1 for item in rec["cases"] if item["status"] == "error")
                    rec["skipped"] = sum(1 for item in rec["cases"] if item["status"] == "skipped")

    try:
        if sandbox == "wsb":
            from fsq_agent.adapters.cli._windows_sandbox import SandboxCommandSpec, execute_in_windows_sandbox

            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="quick_test_replay",
                    current_directory=project_root,
                    output_format="jsonl",
                    non_interactive=True,
                    case_paths=tuple(abs_path for _rel, abs_path, _plat, _name in resolved_items),
                    fail_fast=fail_fast,
                    app=app,
                    target_id=device,
                    user_config_root=server.options.user_config_root,
                ),
                event_callback=_on_event,
                cancel_check=_is_cancelled,
            )
            cancelled = _is_cancelled() or outcome.exit_code == 130
            record_payload = outcome.terminal_record if isinstance(outcome.terminal_record, dict) else {}
            suite_payload = record_payload.get("result") if isinstance(record_payload.get("result"), dict) else record_payload
            suite_status = "cancelled" if cancelled else str(suite_payload.get("status") or ("success" if outcome.exit_code == 0 else "failed"))
            if suite_status not in {"success", "failed", "inconclusive", "cancelled", "error"}:
                suite_status = "success" if outcome.exit_code == 0 else "error"
            cases_out = suite_payload.get("cases") if isinstance(suite_payload.get("cases"), list) else []
            with lock:
                rec = store[batch_id]
                if cases_out:
                    updated_cases = []
                    for idx, (rel_path, abs_path, item_platform, case_name) in enumerate(resolved_items):
                        raw_case = cases_out[idx] if idx < len(cases_out) and isinstance(cases_out[idx], dict) else {}
                        raw_status = str(raw_case.get("status") or ("skipped" if cancelled else suite_status))
                        diag_summary = _diagnosis_summary_from_obj(raw_case.get("diagnosis"))
                        raw_summary = safe_text(str(raw_case.get("summary") or ""), secret_values=())
                        err_msg = None if raw_status in {"success", "skipped"} else (diag_summary or raw_summary or None)
                        updated_cases.append(
                            {
                                "casePath": rel_path,
                                "caseName": case_name,
                                "caseId": str(raw_case.get("case_id") or abs_path.stem.removesuffix(".fsq")),
                                "platform": item_platform,
                                "status": raw_status,
                                "runId": raw_case.get("run_id"),
                                "reportPath": raw_case.get("report_path"),
                                "durationMs": raw_case.get("duration_ms"),
                                "diagnosisSummary": diag_summary,
                                "errorMessage": err_msg,
                                "warnings": [safe_text(str(w), secret_values=()) for w in (raw_case.get("warnings") or [])],
                            }
                        )
                    rec["cases"] = updated_cases
                elif cancelled:
                    rec["cases"] = [
                        {**item, "status": "cancelled"}
                        if item["status"] == "running"
                        else ({**item, "status": "skipped"} if item["status"] == "pending" else item)
                        for item in rec["cases"]
                    ]
                rec["suiteId"] = suite_payload.get("suite_id") or rec["suiteId"]
                rec["suiteResultPath"] = suite_payload.get("suite_result_path")
                rec["status"] = suite_status
                rec["terminal"] = True
                rec["currentCasePath"] = None
                rec["currentIndex"] = None
                rec["completed"] = sum(1 for c in rec["cases"] if c["status"] not in {"pending", "running"})
                rec["passed"] = sum(1 for c in rec["cases"] if c["status"] == "success")
                rec["failed"] = sum(1 for c in rec["cases"] if c["status"] == "failed")
                rec["inconclusive"] = sum(1 for c in rec["cases"] if c["status"] == "inconclusive")
                rec["errorCount"] = sum(1 for c in rec["cases"] if c["status"] == "error")
                rec["skipped"] = sum(1 for c in rec["cases"] if c["status"] == "skipped")
                rec["durationMs"] = suite_payload.get("duration_ms")
                rec["completedAt"] = datetime.now(UTC).isoformat()
                rec["warnings"] = [safe_text(str(w), secret_values=()) for w in (suite_payload.get("warnings") or [])]
                rec["summary"] = f"Batch replay {suite_status}: {rec['passed']}/{rec['total']} passed."
                final_summary = rec["summary"]
            _finish_state(suite_status, final_summary)
            return

        suite_result = replay_quick_test_suite(
            QuickTestSuiteReplayRequest(
                case_paths=[abs_path for _rel, abs_path, _plat, _name in resolved_items],
                current_directory=project_root,
                platform=platform,  # type: ignore[arg-type]
                fail_fast=fail_fast,
                app=app,
                device=device,
                user_config_root=server.options.user_config_root,
            ),
            event_sink=_on_event,
            visual_assertion_policy_resolver=server.options.visual_assertion_policy_resolver,
            cancel_check=_is_cancelled,
        )
        with lock:
            rec = store[batch_id]
            mapped_cases = []
            for idx, item in enumerate(suite_result.cases):
                rel_path = resolved_items[idx][0] if idx < len(resolved_items) else item.case_path.name
                case_name = resolved_items[idx][3] if idx < len(resolved_items) else item.case_id
                diag_summary = _diagnosis_summary_from_obj(item.diagnosis)
                safe_summary = safe_text(item.summary, secret_values=())
                err_msg = None if item.status in {"success", "skipped"} else (diag_summary or safe_summary or None)
                mapped_cases.append(
                    {
                        "casePath": rel_path,
                        "caseName": case_name,
                        "caseId": item.case_id,
                        "platform": item.platform,
                        "status": item.status,
                        "runId": item.run_id,
                        "reportPath": str(item.report_path) if item.report_path is not None else None,
                        "durationMs": item.duration_ms,
                        "diagnosisSummary": diag_summary,
                        "errorMessage": err_msg,
                        "warnings": [safe_text(w, secret_values=()) for w in item.warnings],
                    }
                )
            rec["cases"] = mapped_cases
            rec["suiteId"] = suite_result.suite_id
            rec["suiteResultPath"] = str(suite_result.suite_result_path) if suite_result.suite_result_path is not None else None
            rec["status"] = suite_result.status
            rec["terminal"] = True
            rec["currentCasePath"] = None
            rec["currentIndex"] = None
            rec["completed"] = suite_result.total
            rec["passed"] = suite_result.passed
            rec["failed"] = suite_result.failed
            rec["inconclusive"] = suite_result.inconclusive
            rec["errorCount"] = suite_result.error
            rec["skipped"] = suite_result.skipped
            rec["durationMs"] = suite_result.duration_ms
            rec["completedAt"] = datetime.now(UTC).isoformat()
            rec["warnings"] = [safe_text(w, secret_values=()) for w in suite_result.warnings]
            rec["summary"] = f"Batch replay {suite_result.status}: {suite_result.passed}/{suite_result.total} passed."
            final_status = suite_result.status
            final_summary = rec["summary"]
        _finish_state(final_status, final_summary)
    except ApplicationError as exc:
        error_detail = {"code": exc.code.value, "message": safe_text(exc.message, secret_values=()), "action": exc.action or ""}
        with lock:
            rec = store[batch_id]
            rec["status"] = "error"
            rec["terminal"] = True
            rec["currentCasePath"] = None
            rec["currentIndex"] = None
            rec["completedAt"] = datetime.now(UTC).isoformat()
            rec["summary"] = error_detail["message"]
            rec["errorDetail"] = error_detail
        _finish_state("error", error_detail["message"], error_detail)
    except Exception as exc:  # noqa: BLE001
        error_detail = {
            "code": "quick_test.batch_replay_failed",
            "message": "Quick Test batch replay failed.",
            "action": "Inspect the Cases and target configuration, then retry.",
        }
        with lock:
            rec = store[batch_id]
            rec["status"] = "error"
            rec["terminal"] = True
            rec["currentCasePath"] = None
            rec["currentIndex"] = None
            rec["completedAt"] = datetime.now(UTC).isoformat()
            rec["summary"] = safe_text(str(exc), secret_values=()) or error_detail["message"]
            rec["errorDetail"] = error_detail
        _finish_state("error", rec["summary"], error_detail)
def _prepare(server, request_id, request, sandbox: str | None = None):
    state = server.state
    try:
        if sandbox == "wsb":
            from fsq_agent.adapters.cli._windows_sandbox import SandboxCommandSpec, execute_in_windows_sandbox

            state.transition(request_id, "running", summary="Running Quick Test inside Windows Sandbox (wsb).")
            state.add_event(request_id, {"phase": "running", "label": "Windows Sandbox", "level": "info", "message": "Launching Quick Test inside Windows Sandbox (wsb)."})
            outcome = execute_in_windows_sandbox(
                SandboxCommandSpec(
                    kind="quick_test",
                    current_directory=request.project_directory or _project_root(server),
                    output_format="jsonl",
                    non_interactive=True,
                    goal=request.goal,
                    app=request.app,
                    user_config_root=request.user_config_root,
                ),
                event_callback=lambda event: state.add_event(request_id, event) if isinstance(event, dict) else None,
            )
            state.raise_if_cancelled(request_id)
            payload = outcome.terminal_record if isinstance(outcome.terminal_record, dict) else {}
            status = str(payload.get("status") or ("success" if outcome.exit_code == 0 else "failed"))
            if status not in {"success", "failed", "inconclusive", "cancelled", "error"}:
                status = "success" if outcome.exit_code == 0 else "error"
            run_id = payload.get("run_id") if isinstance(payload.get("run_id"), str) else None
            duration_ms = payload.get("duration_ms") if isinstance(payload.get("duration_ms"), int) else None
            recorded_yaml: str | None = None
            run_dir: Path | None = None
            if outcome.recovered_candidate_bytes:
                recorded_yaml = outcome.recovered_candidate_bytes.decode("utf-8", errors="replace")
                if run_id:
                    ws_root = (request.user_config_root or Path.home() / ".fsq") / "quick-test-runs" / run_id
                    ws_root.mkdir(parents=True, exist_ok=True)
                    (ws_root / "recorded.fsq.yaml").write_bytes(outcome.recovered_candidate_bytes)
                    run_dir = ws_root
            if run_id:
                state.bind_run(request_id, run_id, run_dir)
            summary = safe_text(str(payload.get("summary") or ("Windows Sandbox Quick Test completed." if status == "success" else "Windows Sandbox Quick Test failed.")), secret_values=())
            result_payload: dict[str, Any] = {
                "status": status,
                "sandbox": "wsb",
                "hasRecordedCase": bool(recorded_yaml),
            }
            if duration_ms is not None:
                result_payload["durationMs"] = duration_ms
            if recorded_yaml is not None:
                result_payload["recordedYaml"] = recorded_yaml
            state.finish(request_id, status=status, summary=summary, result=result_payload, report_available=False)
            return
        state.transition(request_id, "preparing", summary="Checking prerequisites and identifying the current goal's application.")
        result = prepare_quick_test(request, check_cancelled=lambda: state.raise_if_cancelled(request_id))
        state.raise_if_cancelled(request_id)
        if request.platform == "ios":
            # Application has resolved the exact device and owns its final execution preflight.
            prepared = PreparedRun(request_id, result.settings, result.workspace_name, result.platform_revision, "explore", result.target_id)
        else:
            prepared = prepare_run(
                request_id=request_id,
                settings=result.settings,
                body={"workspaceName": result.workspace_name, "platform": request.platform, "targetId": result.target_id, "mode": "explore", "goal": request.goal},
                frozen_revision=result.platform_revision,
            )
        prepared.requires_web_search_evidence = result.requires_web_search_evidence
        prepared.quick_test_preparation = result
        prepared.goal = request.goal
        state.raise_if_cancelled(request_id)
        private_values = configured_secret_values(result.settings)
        application = safe_text(result.application, secret_values=private_values)
        if request.platform == "ios":
            state.update_source(request_id, {"goal": safe_text(request.goal, secret_values=private_values, limit=16_000)})
        state.bind_preparation(request_id, workspace_name=result.workspace_name, target_id=result.target_id, application=application, platform_revision=result.platform_revision)
        state.bind_cases_dir(request_id, result.settings.cases.dir)
        server._handles[request_id] = start_execution(prepared, state)
    except TaskCancelledError:
        state.finish(request_id, status="cancelled", summary="Quick Test cancelled.")
    except Exception as error:  # noqa: BLE001 -- preparation must retain only safe classified facts.
        if state.is_cancel_requested(request_id):
            state.finish(request_id, status="cancelled", summary="Quick Test cancelled.")
            return
        if isinstance(error, ApplicationError):
            facts: dict[str, object] = {"code": error.code.value, "message": error.message, "action": error.action or ""}
            if error.details:
                facts["details"] = error.details
        elif isinstance(error, (AndroidPreflightError, MacOSPreflightError, ConfigurationError, ValueError, TypeError)):
            facts = {
                "code": "quick_test.prerequisites",
                "message": "Quick Test runtime prerequisites are not ready.",
                "action": "Recheck Provider, platform, and selected device or browser readiness.",
            }
        else:
            facts = {"code": "quick_test.preparation_failed", "message": "Quick Test preparation could not be completed.", "action": "Check platform prerequisites and the dedicated Workspace."}
        state.finish(request_id, status="error", summary=facts["message"], error=facts)
