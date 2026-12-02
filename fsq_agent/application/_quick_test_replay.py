# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, get_args

from fsq_agent.ai_services import validate_quick_test_web_url
from fsq_agent.application._quick_test import _resolve_explicit_native_app, _validate_windows_target_options
from fsq_agent.application._quick_test_diagnosis import build_quick_test_run_diagnosis
from fsq_agent.application._result_summary import _safe_encoded_values
from fsq_agent.application._strict_replay_core import (
    collect_strict_secret_values,
    execute_strict_replay_core,
    load_strict_case,
    resolve_android_run_serial,
    resolve_ios_run_udid,
)
from fsq_agent.application.contracts import (
    ApplicationError,
    ApplicationErrorCategory,
    ApplicationErrorCode,
    QuickTestReplayRequest,
    QuickTestReplayResult,
)
from fsq_agent.config import ProjectConfig, Settings, load_platform_settings, load_project_config, load_windows_application_catalogue
from fsq_agent.environments import PlatformRuntimeService
from fsq_agent.execution import RunLifecycleService
from fsq_agent.models import (
    AndroidWorkspaceTarget,
    ConfigurationError,
    IOSWorkspaceTarget,
    MacOSWorkspaceTarget,
    WebWorkspaceTarget,
    WindowsWorkspaceTarget,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from fsq_agent.models import AndroidVisualAssertionPolicy, HarnessContext


def _quick_test_runs_root(user_config_root: Path | None) -> Path:
    base = user_config_root.expanduser().resolve() if user_config_root is not None else (Path.home() / ".fsq").resolve()
    return base / "quick-test"


def _resolve_replay_case_path(case_path: Path, current_directory: Path) -> Path:
    candidate = case_path if case_path.is_absolute() else (current_directory / case_path)
    if not candidate.is_file():
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_NOT_FOUND,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=f"Case not found: {case_path}",
            action="Provide an existing *.fsq.yaml Case path.",
        )
    return candidate.resolve()


def _resolve_web_channel_and_executable(explicit_channel: str | None) -> tuple[str, Path]:
    runtime = PlatformRuntimeService()
    supported = get_args(WebWorkspaceTarget.model_fields["browser_channel"].annotation)
    if explicit_channel is not None:
        if explicit_channel not in supported:
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"Unsupported Web browser channel: {explicit_channel}",
                action=f"Pass one of: {', '.join(supported)}.",
            )
        candidates = runtime.discover_web_executables(explicit_channel)
        valid = [path for path in candidates if runtime.web_executable_matches_channel(explicit_channel, path)]
        if len(valid) == 1:
            return explicit_channel, valid[0]
        raise ApplicationError(
            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message=f"Browser channel '{explicit_channel}' is not unambiguously installed on this host.",
            action="Install the selected browser channel or omit --device to auto-detect a single available browser.",
        )

    available: list[tuple[str, Path]] = []
    for channel in supported:
        try:
            candidates = runtime.discover_web_executables(channel)
            valid = [path for path in candidates if runtime.web_executable_matches_channel(channel, path)]
            if len(valid) == 1:
                available.append((channel, valid[0]))
        except Exception:  # noqa: BLE001, S112 - isolate channel discovery.
            continue
    if len(available) == 1:
        return available[0]
    if not available:
        raise ApplicationError(
            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message="No supported Web browser channel is available on this host.",
            action="Install Chrome, Edge, or Chromium before running Web replay.",
        )
    raise ApplicationError(
        code=ApplicationErrorCode.QUICK_TEST_INSUFFICIENT,
        category=ApplicationErrorCategory.REQUEST_VALIDATION,
        message=f"Multiple Web browser channels are available: {', '.join(channel for channel, _ in available)}.",
        action="Pass --device <chrome|msedge|chromium> or configure web.target_id in fsq.yaml.",
        details={"available_channels": [channel for channel, _ in available]},
    )


def _resolve_replay_web_url(raw_url: str) -> str:
    try:
        return validate_quick_test_web_url(raw_url)
    except ValueError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.QUICK_TEST_INVALID_WEB_ADDRESS,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=str(exc),
            action="Provide a complete http:// or https:// URL without credentials.",
        ) from exc


def _resolve_native_app_source(
    *,
    request_app: str | None,
    project_app: str | None,
    case_app_id: str | None,
) -> tuple[str | None, bool, str | None]:
    """Apply strict 3-tier precedence: CLI --app > project fsq.yaml > Case header appId."""
    if request_app is not None:
        return request_app, False, "cli"
    if project_app is not None:
        return project_app, True, "project_config"
    if case_app_id is not None and case_app_id.strip():
        return case_app_id.strip(), False, "case_header"
    return None, False, None


def _bind_native_replay_target(
    *,
    platform: str,
    target: AndroidWorkspaceTarget | MacOSWorkspaceTarget | IOSWorkspaceTarget | WindowsWorkspaceTarget,
    settings: Settings,
    android_serial: str | None,
    ios_udid: str | None,
    preset_id: str | None,
    source: str,
    launch_args: Sequence[str] = (),
) -> dict[str, object]:
    if isinstance(target, AndroidWorkspaceTarget):
        settings.harness.android.app_id = target.app_id
        settings.harness.android.serial = android_serial
        return {"platform": "android", "app_id": target.app_id, "device": android_serial, "source": source}
    if isinstance(target, IOSWorkspaceTarget):
        settings.harness.ios.bundle_id = target.bundle_id
        settings.harness.ios.app_path = target.app_path
        settings.harness.ios.udid = ios_udid
        resolved: dict[str, object] = {"platform": "ios", "device": ios_udid, "source": source}
        if target.bundle_id:
            resolved["bundle_id"] = target.bundle_id
        if target.app_path is not None:
            resolved["app_path"] = str(target.app_path)
        return resolved
    if isinstance(target, MacOSWorkspaceTarget):
        settings.harness.macos.bundle_id = target.bundle_id
        settings.harness.macos.app_path = target.app_path
        resolved = {"platform": "macos", "source": source}
        if target.bundle_id:
            resolved["bundle_id"] = target.bundle_id
        if target.app_path is not None:
            resolved["app_path"] = str(target.app_path)
        return resolved
    # Windows
    settings.harness.windows.app_path = target.app_path
    settings.harness.windows.window_title_re = target.window_title_re
    settings.harness.windows.launch_args = list(launch_args)
    resolved = {"platform": "windows", "app_path": str(target.app_path), "source": source}
    if target.window_title_re:
        resolved["window_title_re"] = target.window_title_re
    if launch_args:
        resolved["launch_args"] = list(launch_args)
    if preset_id:
        resolved["preset_id"] = preset_id
    return resolved


def replay_quick_test(
    request: QuickTestReplayRequest,
    *,
    event_sink: Callable[[dict[str, object]], object] | None = None,
    visual_assertion_policy_resolver: Callable[[HarnessContext, int], AndroidVisualAssertionPolicy | None] | None = None,
) -> QuickTestReplayResult:
    """Deterministically replay one FSQ Case without Workspace registration, fsq init, or LLM target inference."""
    replay_secrets: tuple[str, ...] = ()

    def _emit_progress(payload: dict[str, object]) -> None:
        if event_sink is None:
            return
        sanitized = RunLifecycleService.safe_value(dict(payload), replay_secrets)
        sanitized = _safe_encoded_values(sanitized, replay_secrets)
        if isinstance(sanitized, dict):
            event_sink(sanitized)

    _emit_progress({"phase": "preparing", "message": "Preparing Quick Test Case replay..."})

    current_directory = request.current_directory.expanduser().resolve()
    case_path = _resolve_replay_case_path(request.case_path, current_directory)
    case, source_before = load_strict_case(case_path)
    platform = case.config.platform

    _validate_windows_target_options(platform, launch_args=request.launch_args, window_title_re=request.window_title_re)

    if platform == "web" and request.app is not None:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="--app is not supported for Web Cases.",
            action="Use --url to override the Web base URL or --device to select a browser channel.",
        )
    if platform != "web" and request.url is not None:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="--url is supported only for Web Cases.",
            action="Omit --url or replay a Web Case.",
        )
    if platform in {"windows", "macos"} and request.device is not None:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=f"--device is not supported for {platform} Cases.",
            action="Omit --device for desktop platforms.",
        )

    project_config: ProjectConfig | None = None
    try:
        project_config = load_project_config(current_directory)
    except ConfigurationError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.CONFIGURATION_INVALID,
            category=ApplicationErrorCategory.CONFIGURATION,
            message=str(exc),
            action="Fix or remove the invalid fsq.yaml configuration.",
            details=getattr(exc, "context", None) or {},
        ) from exc
    platform_cfg = project_config.platform_config(platform) if project_config is not None else None

    quick_test_root = _quick_test_runs_root(request.user_config_root)
    runs_dir = quick_test_root / ".fsq" / "runs" / platform
    settings = load_platform_settings(platform, user_config_root=request.user_config_root).model_copy(deep=True)
    settings.workspace.root_dir = quick_test_root
    settings.output.runs_dir = runs_dir
    settings.cases.dir = case_path.parent

    android_serial: str | None = None
    ios_udid: str | None = None
    resolved_target: dict[str, object]

    if platform == "web":
        raw_url = request.url if request.url is not None else (platform_cfg.url if platform_cfg is not None else None)
        validated_url = _resolve_replay_web_url(raw_url) if raw_url is not None else None
        effective_channel = request.device if request.device is not None else (platform_cfg.target_id if platform_cfg is not None else None)
        channel, executable = _resolve_web_channel_and_executable(effective_channel)
        settings.harness.web.channel = channel
        settings.harness.web.browser_executable_path = executable
        if validated_url is not None:
            settings.harness.web.base_url = validated_url
        url_source = "cli" if request.url is not None else ("project_config" if (platform_cfg is not None and platform_cfg.url is not None) else "default")
        device_source = "cli" if request.device is not None else ("project_config" if (platform_cfg is not None and platform_cfg.target_id is not None) else "default")
        resolved_target = {
            "platform": "web",
            "channel": channel,
            "browser_executable_path": str(executable),
            "source": url_source if validated_url is not None else device_source,
        }
        if validated_url is not None:
            resolved_target["url"] = validated_url
    else:
        raw_app, from_project_config, app_source = _resolve_native_app_source(
            request_app=request.app,
            project_app=platform_cfg.app if platform_cfg is not None else None,
            case_app_id=case.config.app_id,
        )
        if raw_app is None or app_source is None:
            raise ApplicationError(
                code=ApplicationErrorCode.QUICK_TEST_APPLICATION_MISSING,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message=f"No target application resolved for {platform} Case '{case.id}'.",
                action="Provide --app <target> on the command line or configure the platform target in fsq.yaml.",
                details={"platform": platform, "case_id": case.id},
            )
        effective_device = request.device if request.device is not None else (platform_cfg.target_id if platform_cfg is not None else None)
        if platform == "android":
            android_serial = resolve_android_run_serial(settings, effective_device)
        elif platform == "ios":
            ios_udid = resolve_ios_run_udid(settings, effective_device)
        windows_catalogue = load_windows_application_catalogue() if platform == "windows" else None
        base_dir = project_config.root_dir if (from_project_config and project_config is not None) else current_directory
        target, _display_name, preset_id = _resolve_explicit_native_app(
            platform=platform,
            raw_app=raw_app,
            target_id=android_serial or ios_udid,
            physical_ios=False,
            base_dir=base_dir,
            from_project_config=from_project_config,
            project_config=project_config,
            catalogue=windows_catalogue,
            runtime=PlatformRuntimeService(),
        )
        if isinstance(target, WindowsWorkspaceTarget) and request.window_title_re is not None:
            target = target.model_copy(update={"window_title_re": request.window_title_re})
        resolved_target = _bind_native_replay_target(
            platform=platform,
            target=target,
            settings=settings,
            android_serial=android_serial,
            ios_udid=ios_udid,
            preset_id=preset_id,
            source=app_source,
            launch_args=request.launch_args,
        )

    replay_secrets = collect_strict_secret_values(settings)
    os.makedirs(runs_dir, exist_ok=True)
    _emit_progress({"phase": "running", "case_id": case.id, "platform": platform, "message": f"Replaying Case '{case.id}'..."})

    def _forward_runner_event(raw_event: dict[str, object]) -> None:
        if event_sink is None:
            return
        forwarded = dict(raw_event)
        if not forwarded.get("phase"):
            forwarded["phase"] = "running"
        _emit_progress(forwarded)

    core_result = execute_strict_replay_core(
        case_path=case_path,
        case=case,
        source_before=source_before,
        settings=settings,
        workspace_root=quick_test_root,
        workspace_name="quick-test",
        platform=platform,
        android_serial=android_serial,
        ios_udid=ios_udid,
        visual_assertion_policy_resolver=visual_assertion_policy_resolver,
        generate_html_report=True,
        event_callback=_forward_runner_event if event_sink is not None else None,
        extra_secrets=replay_secrets,
    )
    _emit_progress({"phase": "finalizing", "run_id": core_result.run_id, "status": core_result.status, "message": "Finalizing Quick Test replay result..."})
    replay_diagnosis = build_quick_test_run_diagnosis(
        status=core_result.status,
        summary=core_result.summary,
        execution_result_path=core_result.execution_result_path,
        evidence_manifest_path=core_result.evidence_manifest_path,
        repro_case_path=case_path,
        report_path=core_result.report_html_path,
        warnings=core_result.warnings,
        secrets=replay_secrets,
    )
    return QuickTestReplayResult(
        run_id=core_result.run_id,
        platform=platform,
        case_id=case.id,
        case_path=case_path,
        status=core_result.status,
        summary=core_result.summary,
        duration_ms=core_result.duration_ms,
        report_path=core_result.report_html_path,
        execution_result_path=core_result.execution_result_path,
        evidence_manifest_path=core_result.evidence_manifest_path,
        resolved_target=resolved_target,
        diagnosis=replay_diagnosis,
        warnings=list(core_result.warnings),
    )
