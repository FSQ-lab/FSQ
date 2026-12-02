# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from fsq_agent._capability_bootstrap import ai_assertion_capability_names, build_capability_registry, steps_require_provider
from fsq_agent._strict_visual import prepare_strict_visual_evaluator
from fsq_agent.application._result_summary import _safe_encoded_values
from fsq_agent.application.contracts import ApplicationError, ApplicationErrorCategory, ApplicationErrorCode
from fsq_agent.case_dsl import FsqCaseLoader, FsqExecutableStepAdapter
from fsq_agent.config import Settings, validate_strict_core_settings
from fsq_agent.core import ArtifactStore, EvidenceRecorder, HarnessFactory, RuntimeSecretStore
from fsq_agent.environments import AndroidDeviceDiscovery, IOSDeviceDiscovery
from fsq_agent.execution import (
    RunLifecycleService,
    RunSource,
    allocate_run,
    collect_strict_lifecycle_cases,
    load_run_metadata,
    run_strict_lifecycle_case,
    transition_run,
)
from fsq_agent.models import AndroidVisualAssertionPolicy, ConfigurationError, EvidenceBundle, FsqCase, HarnessContext, ReportArtifact, RunnerEvent
from fsq_agent.report import generate_static_run_report

if TYPE_CHECKING:
    from collections.abc import Callable


@dataclass(frozen=True)
class StrictReplayCoreCollaborators:
    build_capability_registry: Callable[..., object] = build_capability_registry
    collect_strict_lifecycle_cases: Callable[..., list[tuple[Path, FsqCase]]] = collect_strict_lifecycle_cases
    to_executable_steps: Callable[[object, FsqCase], list] | None = None
    steps_require_provider: Callable[..., bool] = steps_require_provider
    validate_strict_core_settings: Callable[..., None] = validate_strict_core_settings
    allocate_run: Callable[..., object] = allocate_run
    transition_run: Callable[..., object] = transition_run
    load_run_metadata: Callable[[Path], object] = load_run_metadata
    create_harness: Callable[..., object] | None = None
    from_secret_settings: Callable[..., object] | None = None
    run_strict_lifecycle_case: Callable[..., ReportArtifact] = run_strict_lifecycle_case
    prepare_strict_visual_evaluator: Callable[..., object] = prepare_strict_visual_evaluator
    generate_static_run_report: Callable[[Path, dict[str, object]], Path] = generate_static_run_report


@dataclass(frozen=True)
class StrictReplayCoreResult:
    run_id: str
    run_dir: Path
    status: str
    summary: str
    artifact: ReportArtifact
    report_html_path: Path | None
    execution_result_path: Path | None
    evidence_manifest_path: Path | None
    duration_ms: int | None
    warnings: list[str]


def invalid_case_error(error: ConfigurationError) -> ApplicationError:
    return ApplicationError(
        code=ApplicationErrorCode.CASE_INVALID,
        category=ApplicationErrorCategory.REQUEST_VALIDATION,
        message=str(error).splitlines()[0],
        action="Correct the FSQ Case and retry.",
        details=error.context,
    )


def resolve_android_run_serial(settings: Settings, explicit_serial: str | None = None, *, discover: Callable[[], object] | None = None) -> str:
    requested = (explicit_serial or "").strip()
    if requested:
        return requested
    configured = (getattr(getattr(settings.harness, "android", None), "serial", None) or "").strip()
    if configured:
        return configured
    discovery = (discover or AndroidDeviceDiscovery().discover)()
    if discovery.error_code:
        raise ApplicationError(
            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message=discovery.error_message or "Android device discovery failed.",
            action="Start the local ADB server and connect one online authorized Android device.",
            details={"error_code": discovery.error_code},
        )
    online = [device for device in discovery.devices if device.state == "device"]
    if len(online) == 1:
        return online[0].serial
    if not online:
        raise ApplicationError(
            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message="No authorized online Android device is available.",
            action="Connect an Android device, enable USB debugging, and authorize this computer.",
        )
    raise ApplicationError(
        code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
        category=ApplicationErrorCategory.UNAVAILABLE,
        message="Multiple online Android devices require explicit selection.",
        action="Select a device with --device / Control Plane, or leave a single online authorized Android device connected.",
    )


def resolve_ios_run_udid(settings: Settings, explicit_udid: str | None = None, *, discover: Callable[[], object] | None = None) -> str:
    requested = (explicit_udid or "").strip()
    if requested:
        if any(char.isspace() for char in requested):
            raise ApplicationError(
                code=ApplicationErrorCode.CASE_INVALID,
                category=ApplicationErrorCategory.REQUEST_VALIDATION,
                message="iOS UDID must not contain whitespace.",
                action="Pass a valid Simulator or physical device UDID.",
            )
        discovery = (discover or IOSDeviceDiscovery().discover)()
        if discovery.error_code:
            raise ApplicationError(
                code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                category=ApplicationErrorCategory.UNAVAILABLE,
                message=discovery.error_message or "iOS device discovery failed.",
                action="Verify full Xcode tools and boot one iOS Simulator or connect one physical iOS device.",
                details={"error_code": discovery.error_code},
            )
        matched = [device for device in discovery.devices if device.udid == requested]
        if not matched:
            raise ApplicationError(
                code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                category=ApplicationErrorCategory.UNAVAILABLE,
                message="The requested iOS UDID was not found in current Simulator or physical device inventory.",
                action="Boot or connect the requested iOS target, or inspect available targets.",
            )
        usable_match = next(
            (device for device in matched if (device.kind == "simulator" and device.state == "booted") or (device.kind == "device" and device.state == "connected")),
            None,
        )
        if usable_match is None:
            raise ApplicationError(
                code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
                category=ApplicationErrorCategory.UNAVAILABLE,
                message=f"The requested iOS {matched[0].kind} target is currently {matched[0].state}.",
                action="Boot the Simulator or unlock/connect the physical iOS device before running.",
            )
        return usable_match.udid
    configured = (getattr(getattr(settings.harness, "ios", None), "udid", None) or "").strip()
    if configured:
        return configured
    discovery = (discover or IOSDeviceDiscovery().discover)()
    if discovery.error_code:
        raise ApplicationError(
            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message=discovery.error_message or "iOS device discovery failed.",
            action="Verify full Xcode tools and boot one iOS Simulator or connect one physical iOS device.",
            details={"error_code": discovery.error_code},
        )
    usable = [device for device in discovery.devices if (device.kind == "simulator" and device.state == "booted") or (device.kind == "device" and device.state == "connected")]
    if len(usable) == 1:
        return usable[0].udid
    if not usable:
        raise ApplicationError(
            code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
            category=ApplicationErrorCategory.UNAVAILABLE,
            message="No booted iOS Simulator or connected physical iOS device is available.",
            action="Boot an iOS Simulator (`xcrun simctl boot <UDID>`) or connect and unlock a physical iOS device.",
        )
    raise ApplicationError(
        code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
        category=ApplicationErrorCategory.UNAVAILABLE,
        message="Multiple usable iOS targets require explicit UDID selection.",
        action="Leave a single booted Simulator / connected iOS device active for CLI execution, or pass --device / --udid.",
    )


def load_strict_case(case_path: Path) -> tuple[FsqCase, bytes]:
    source_before = case_path.read_bytes()
    try:
        case = FsqCaseLoader().load_case(case_path)
    except ConfigurationError as exc:
        raise invalid_case_error(exc) from exc
    return case, source_before


def _legacy_report_status(path: Path) -> tuple[str, str]:
    import json

    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    summary = payload.get("summary") or {}
    status = str(summary.get("status") or ("passed" if summary.get("failed_steps", 0) == 0 else "failed"))
    failed = int(summary.get("failed_steps", 0))
    messages = {
        "passed": "Case passed.",
        "inconclusive": "Case completed with inconclusive visual verification.",
        "incomplete": "Case completed with inconclusive visual verification.",
        "cancelled": "Case execution was cancelled.",
        "error": "Case execution errored.",
    }
    return status, messages.get(status, f"Case failed with {failed} failed step(s).")


def collect_strict_secret_values(
    settings: Settings,
    *,
    extra_secrets: tuple[str | None, ...] = (),
) -> tuple[str, ...]:
    candidates: list[str | None] = [
        *settings.runtime_secrets.private_values().values(),
        settings.agent_runtime.api_key,
    ]
    ios = getattr(settings.harness, "ios", None)
    if ios is not None:
        candidates.extend((ios.xcode_org_id, ios.xcode_signing_id, ios.updated_wda_bundle_id))
    candidates.extend(extra_secrets)
    return tuple(value for value in candidates if isinstance(value, str) and value)


class _StreamingEvidenceRecorder(EvidenceRecorder):
    def __init__(self, *, event_callback: Callable[[dict[str, object]], None], **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._event_callback = event_callback

    def record_event(self, event: RunnerEvent) -> None:
        super().record_event(event)
        sanitized = RunLifecycleService.safe_value(event.model_dump(mode="json"), self._secret_values)
        sanitized = _safe_encoded_values(sanitized, self._secret_values)
        if isinstance(sanitized, dict):
            self._event_callback(sanitized)


def _callable_accepts_recorder(fn: Callable[..., object]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "recorder" in params or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def execute_strict_replay_core(
    *,
    case_path: Path,
    case: FsqCase,
    source_before: bytes,
    settings: Settings,
    workspace_root: Path,
    workspace_name: str,
    platform: str,
    android_serial: str | None = None,
    ios_udid: str | None = None,
    visual_assertion_policy_resolver: Callable[[HarnessContext, int], AndroidVisualAssertionPolicy | None] | None = None,
    generate_html_report: bool = False,
    collaborators: StrictReplayCoreCollaborators | None = None,
    event_callback: Callable[[dict[str, object]], None] | None = None,
    extra_secrets: tuple[str | None, ...] = (),
) -> StrictReplayCoreResult:
    """Execute one deterministic strict Case run without requiring a registered Workspace."""
    ops = collaborators or StrictReplayCoreCollaborators()
    registry = ops.build_capability_registry(platform=platform)
    snapshot = registry.snapshot()
    try:
        lifecycle_cases = ops.collect_strict_lifecycle_cases(case_path=case_path, case=case, settings=settings)
        if ops.to_executable_steps is not None:
            resolved_steps = {path.resolve(): ops.to_executable_steps(snapshot, item) for path, item in lifecycle_cases}
        else:
            adapter = FsqExecutableStepAdapter(registry_snapshot=snapshot)
            resolved_steps = {path.resolve(): adapter.to_executable_steps(item) for path, item in lifecycle_cases}
    except ConfigurationError as exc:
        raise invalid_case_error(exc) from exc

    secret_factory = ops.from_secret_settings or RuntimeSecretStore.from_settings
    runtime_secret_store = secret_factory(settings.runtime_secrets)
    try:
        RunLifecycleService.preflight_steps([step for steps in resolved_steps.values() for step in steps], runtime_secret_store, registry=registry)
    except ConfigurationError as exc:
        raise invalid_case_error(exc) from exc

    requires_ai = any(ops.steps_require_provider(steps, snapshot, ai_assertion_capability_names(platform)) for steps in resolved_steps.values())
    ops.validate_strict_core_settings(settings, requires_ai_assertion=requires_ai)

    metadata = ops.allocate_run(
        workspace=workspace_root,
        workspace_name=workspace_name,
        platform=platform,
        source_id=case.id,
        mode="strict",
        source=RunSource(
            kind="case",
            case_id=case.id,
            case_path=str(case_path.relative_to(workspace_root)) if case_path.is_relative_to(workspace_root) else case_path.name,
        ),
        platform_runs_dir=Path(settings.output.runs_dir),
    )
    run_id = metadata.run_id
    run_dir = Path(settings.output.runs_dir) / run_id
    harness = None
    execution_failed = False
    secret_values = collect_strict_secret_values(settings, extra_secrets=extra_secrets)
    try:
        metadata = ops.transition_run(run_dir, metadata, "running")
        artifact_store = ArtifactStore(run_dir=run_dir, secret_values=secret_values)
        evaluator = ops.prepare_strict_visual_evaluator(settings, requires_ai_assertion=requires_ai)
        harness_creator = ops.create_harness or HarnessFactory().create_harness
        harness = harness_creator(
            platform=platform,
            harness_settings=settings.harness,
            artifact_store=artifact_store,
            ai_assertion_evaluator=evaluator,
            visual_assertion_policy_resolver=visual_assertion_policy_resolver,
            runtime_secret_settings=settings.runtime_secrets,
            app_id=(settings.harness.android.app_id or case.config.app_id) if platform == "android" else None,
            serial=android_serial,
            bundle_id=((settings.harness.ios.bundle_id or case.config.app_id) if platform == "ios" else settings.harness.macos.bundle_id if platform == "macos" else None),
            udid=ios_udid,
        )
        lifecycle_kwargs: dict[str, object] = {
            "case_path": case_path,
            "case": case,
            "settings": settings,
            "harness": harness,
            "output_dir": run_dir,
            "run_id": run_id,
            "registry": registry,
            "registry_snapshot": snapshot,
            "resolve_steps": lambda steps, _case: steps,
            "post_action_delay_seconds": settings.execution.post_action_delay_seconds,
            "runtime_secret_store": runtime_secret_store,
            "resolved_steps_by_path": resolved_steps,
            "cases_by_path": {path.resolve(): item for path, item in lifecycle_cases},
        }
        if event_callback is not None and _callable_accepts_recorder(ops.run_strict_lifecycle_case):
            lifecycle_kwargs["recorder"] = _StreamingEvidenceRecorder(
                event_callback=event_callback,
                run_id=run_id,
                output_dir=run_dir,
                metadata={"root_case_path": case_path.name, "root_case_id": case.id},
                secret_values=secret_values,
            )
        artifact = ops.run_strict_lifecycle_case(**lifecycle_kwargs)
    except BaseException as exc:
        execution_failed = True
        cancelled = isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)) or type(exc).__name__ in {"TaskCancelledError", "RunCancelled", "ExecutionCancelled"}
        lifecycle = RunLifecycleService()
        try:
            try:
                frozen = lifecycle.load_result(run_dir)
            except FileNotFoundError:
                try:
                    evidence = lifecycle.read_evidence(run_dir)
                except FileNotFoundError:
                    evidence = EvidenceBundle(run_id=run_id, bundle_id=f"{run_id}-evidence")
                frozen = lifecycle.freeze(
                    run_dir,
                    metadata,
                    bundle=evidence,
                    status="cancelled" if cancelled else "error",
                    summary="Execution cancelled." if cancelled else "Execution infrastructure failed.",
                )
            current = ops.load_run_metadata(run_dir)
            if current.status in {"preparing", "running", "finalizing"}:
                lifecycle.finalize(run_dir, current, execution_result=frozen)
        except Exception:  # noqa: BLE001, S110 - original failure and allocated identity must survive finalization failure.
            pass
        raise ApplicationError(
            code=ApplicationErrorCode.RUN_CANCELLED if cancelled else ApplicationErrorCode.RUN_EXECUTION_FAILED,
            category=ApplicationErrorCategory.INTERNAL,
            message="Execution cancelled." if cancelled else "Run execution failed.",
            action="Inspect the allocated Run evidence.",
            details={"run_id": run_id, "platform": platform, "exception_type": type(exc).__name__},
        ) from exc
    finally:
        close_harness = getattr(harness, "close", None)
        if callable(close_harness):
            try:
                close_harness()
            except Exception as cleanup_exc:
                if not execution_failed:
                    raise ApplicationError(
                        code=ApplicationErrorCode.RUN_EXECUTION_FAILED,
                        category=ApplicationErrorCategory.INTERNAL,
                        message="Run harness cleanup failed.",
                        action="Inspect the allocated Run evidence.",
                        details={"run_id": run_id, "platform": platform, "exception_type": type(cleanup_exc).__name__},
                    ) from cleanup_exc

    if case_path.read_bytes() != source_before:
        raise ApplicationError(
            code=ApplicationErrorCode.RUN_SOURCE_CHANGED,
            category=ApplicationErrorCategory.CONFIGURATION,
            message="Case source changed during execution.",
            action="Inspect the frozen source and recorded result.",
            details={"run_id": run_id, "platform": platform},
        )

    completed = ops.load_run_metadata(run_dir) if (run_dir / "run.json").is_file() else None
    duration_ms: int | None = None
    if completed and completed.execution_result:
        status = completed.status
        summary = completed.result.summary
        duration_ms = getattr(completed, "duration_ms", None)
    else:
        legacy_status, summary = _legacy_report_status(artifact.path)
        status = {"passed": "success", "incomplete": "inconclusive"}.get(legacy_status, legacy_status)

    warnings: list[str] = ["case.suffix_deprecated: rename this Case to *.fsq.yaml"] if case_path.name.endswith(".codex.yaml") else []
    report_html_path: Path | None = (run_dir / "report.html") if (run_dir / "report.html").is_file() else None
    if generate_html_report and report_html_path is None and completed is not None:
        try:
            facts = {
                **completed.model_dump(mode="json"),
                "status": completed.status,
                "liveness": "completed",
                "persisted_status": completed.status,
            }
            try:
                facts["normalized_evidence"] = RunLifecycleService().read_evidence(run_dir)
            except FileNotFoundError:
                pass
            report_html_path = ops.generate_static_run_report(run_dir, facts)
        except Exception:  # noqa: BLE001 - HTML report rendering must not overwrite frozen execution truth.
            warnings.append("run.report_html_unavailable: static HTML report could not be generated; frozen execution result is preserved.")

    execution_result_path = (run_dir / "execution-result.json") if (run_dir / "execution-result.json").is_file() else None
    evidence_manifest_path = artifact.evidence_manifest_path or ((run_dir / "evidence-manifest.json") if (run_dir / "evidence-manifest.json").is_file() else None)
    return StrictReplayCoreResult(
        run_id=run_id,
        run_dir=run_dir,
        status=status,
        summary=summary,
        artifact=artifact,
        report_html_path=report_html_path,
        execution_result_path=execution_result_path,
        evidence_manifest_path=evidence_manifest_path,
        duration_ms=duration_ms,
        warnings=warnings,
    )
