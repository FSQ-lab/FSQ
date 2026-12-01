# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Never, Protocol

from fsq_agent._capability_bootstrap import build_capability_registry, steps_require_provider
from fsq_agent._strict_visual import prepare_strict_visual_evaluator
from fsq_agent.ai_services import CaseSuggestionAnalysis
from fsq_agent.application._strict_replay_core import (
    StrictReplayCoreCollaborators,
    execute_strict_replay_core,
    invalid_case_error,
    resolve_android_run_serial,
    resolve_ios_run_udid,
)
from fsq_agent.application.contracts import (
    ApplicationError,
    ApplicationErrorCategory,
    ApplicationErrorCode,
    CaseTestRequest,
    CaseTestResult,
    WorkspaceRequest,
)
from fsq_agent.application.workspace import require_initialized_workspace
from fsq_agent.case_dsl import FsqCaseLoader, FsqCaseSerializer, FsqExecutableStepAdapter
from fsq_agent.config import Settings, list_workspace_registry, load_workspace_platform_settings, validate_strict_core_settings
from fsq_agent.core import HarnessFactory, RuntimeSecretStore
from fsq_agent.environments import AndroidDeviceDiscovery, IOSDeviceDiscovery
from fsq_agent.execution import RunStepCounts, allocate_run, collect_strict_lifecycle_cases, load_run_metadata, run_strict_lifecycle_case, transition_run
from fsq_agent.models import AndroidVisualAssertionPolicy, ConfigurationError, HarnessContext

_MAX_FACT_ITEMS = 100
_MAX_FACT_STRING = 2_000
_MAX_FACT_BYTES = 200_000


class _SuggestionAnalyzer(Protocol):
    def analyze(self, *, parsed_case: dict[str, object], execution_report: dict[str, object]) -> CaseSuggestionAnalysis: ...


def _resolve_android_run_serial(settings: Settings) -> str:
    return resolve_android_run_serial(settings, discover=AndroidDeviceDiscovery().discover)


def _resolve_ios_run_udid(settings: Settings, explicit_udid: str | None = None) -> str:
    return resolve_ios_run_udid(settings, explicit_udid, discover=IOSDeviceDiscovery().discover)


def execute_case_test(
    request: CaseTestRequest,
    *,
    suggestion_analyzer_factory: Callable[[Settings], _SuggestionAnalyzer] | None,
    visual_assertion_policy_resolver: Callable[[HarnessContext, int], AndroidVisualAssertionPolicy | None] | None = None,
) -> CaseTestResult:
    if request.udid is not None and request.platform != "ios":
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="--udid is supported only with --platform ios.",
            action="Omit --udid or select --platform ios.",
        )
    workspace = require_initialized_workspace(WorkspaceRequest(current_directory=request.current_directory))
    settings = load_workspace_platform_settings(workspace.workspace, request.platform)
    try:
        case_path = _resolve_case_path(request.case_path, settings.cases.dir, request.current_directory)
    except FileNotFoundError as exc:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_NOT_FOUND,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message=str(exc),
            action="Provide an existing *.fsq.yaml Case path.",
        ) from exc
    source_before = case_path.read_bytes()
    try:
        case = FsqCaseLoader().load_case(case_path)
    except ConfigurationError as exc:
        raise _invalid_case_error(exc) from exc
    if case.config.platform != request.platform:
        raise ApplicationError(
            code=ApplicationErrorCode.CASE_INVALID,
            category=ApplicationErrorCategory.REQUEST_VALIDATION,
            message="Case platform does not match the requested platform.",
            details={"case_platform": case.config.platform, "requested_platform": request.platform},
        )

    android_serial: str | None = None
    ios_udid: str | None = None
    settings = settings.model_copy(deep=True)
    if request.platform == "android":
        android_serial = _resolve_android_run_serial(settings)
        settings.harness.android.serial = android_serial
        settings.harness.android.app_id = settings.harness.android.app_id or case.config.app_id
    elif request.platform == "ios":
        ios_udid = _resolve_ios_run_udid(settings, request.udid)
        settings.harness.ios.udid = ios_udid
        settings.harness.ios.bundle_id = settings.harness.ios.bundle_id or case.config.app_id
    elif request.platform == "macos":
        configured_macos_bundle = settings.harness.macos.bundle_id
        settings.harness.macos.bundle_id = (case.config.app_id or configured_macos_bundle) if configured_macos_bundle in {None, "auto"} else configured_macos_bundle

    workspace_name = _registered_workspace_name(workspace.workspace)
    core_result = execute_strict_replay_core(
        case_path=case_path,
        case=case,
        source_before=source_before,
        settings=settings,
        workspace_root=workspace.workspace,
        workspace_name=workspace_name,
        platform=request.platform,
        android_serial=android_serial,
        ios_udid=ios_udid,
        visual_assertion_policy_resolver=visual_assertion_policy_resolver,
        generate_html_report=False,
        collaborators=StrictReplayCoreCollaborators(
            build_capability_registry=build_capability_registry,
            collect_strict_lifecycle_cases=collect_strict_lifecycle_cases,
            to_executable_steps=lambda snap, item: FsqExecutableStepAdapter(registry_snapshot=snap).to_executable_steps(item),
            steps_require_provider=steps_require_provider,
            validate_strict_core_settings=validate_strict_core_settings,
            allocate_run=allocate_run,
            transition_run=transition_run,
            load_run_metadata=load_run_metadata,
            create_harness=HarnessFactory().create_harness,
            from_secret_settings=RuntimeSecretStore.from_settings,
            run_strict_lifecycle_case=run_strict_lifecycle_case,
            prepare_strict_visual_evaluator=prepare_strict_visual_evaluator,
        ),
    )
    run_id = core_result.run_id
    run_dir = core_result.run_dir
    artifact = core_result.artifact
    status = core_result.status
    summary = core_result.summary
    suggestion_path = None
    candidate_case_path = None
    warnings = list(core_result.warnings)
    processing = {}
    if request.suggest:
        try:
            if suggestion_analyzer_factory is None:
                _raise_suggestion_not_configured(run_id, artifact.path)
            report_path = artifact.path.with_suffix(".json")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            analysis = suggestion_analyzer_factory(settings).analyze(
                parsed_case={"config": case.config.model_dump(mode="json", by_alias=True), "commands": case.commands}, execution_report=_bounded_execution_facts(report)
            )
            suggestion_path, candidate_case_path = _write_analysis_artifacts(
                run_dir=run_dir,
                source_case=case_path,
                parsed_source=case,
                source_platform=case.config.platform,
                execution_status="passed" if status == "success" else status,
                execution_summary=summary,
                analysis=analysis,
            )
            processing["suggestion"] = {"status": "success", "path": suggestion_path.name}
            if candidate_case_path is not None:
                processing["suggestion"]["candidate_case_path"] = candidate_case_path.name
        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            processing["suggestion"] = {"status": "cancelled", "code": "case.suggestion_cancelled", "error_type": type(exc).__name__}
            warnings.append("case.suggestion_cancelled: analysis interrupted; the completed execution is preserved.")
        except Exception as exc:  # noqa: BLE001 - suggestion failure cannot replace execution truth.
            warnings.append("case.suggestion_failed: analysis failed; the execution result is preserved.")
            processing["suggestion"] = {"status": "failed", "code": "case.suggestion_failed", "error_type": type(exc).__name__}
        try:
            _atomic_write(run_dir / "suggestion-processing.json", json.dumps(processing))
        except OSError:
            warnings.append("case.suggestion_failed: analysis status could not be persisted; execution result is preserved.")
            processing["suggestion"] = {**processing.get("suggestion", {}), "status": "failed", "code": "case.suggestion_failed", "persistence": "unavailable"}
    return CaseTestResult(
        run_id=run_id,
        status=status,
        summary=summary,
        report_path=artifact.path,
        evidence_manifest_path=artifact.evidence_manifest_path,
        suggestion_path=suggestion_path,
        candidate_case_path=candidate_case_path,
        warnings=warnings,
        processing=processing,
    )


def _raise_analysis_error(error: BaseException, run_id: str, report_path: Path) -> Never:
    if not isinstance(error, Exception) or isinstance(error, ApplicationError):
        raise error
    raise ApplicationError(
        code=ApplicationErrorCode.CASE_SUGGESTION_FAILED,
        category=ApplicationErrorCategory.UNAVAILABLE,
        message="Case suggestion analysis failed.",
        action="The completed Run is preserved. Check Provider readiness and retry suggestion analysis.",
        details={"run_id": run_id, "report_path": str(report_path)},
    ) from error


def _resolve_case_path(value: Path, cases_dir: Path, current_directory: Path) -> Path:
    candidates = [value] if value.is_absolute() else [cases_dir / value, current_directory / value]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(f"Case not found: {value}")


def _registered_workspace_name(workspace_root: Path) -> str:
    resolved = workspace_root.resolve()
    entry = next((item for item in list_workspace_registry() if item.root_path.resolve() == resolved), None)
    if entry is None:
        raise ApplicationError(
            code=ApplicationErrorCode.WORKSPACE_NOT_INITIALIZED,
            category=ApplicationErrorCategory.WORKSPACE_CONFIGURATION,
            message="Current directory is not a registered Workspace.",
            action="Run fsq init from this exact directory.",
        )
    return entry.name


def _invalid_case_error(error: ConfigurationError) -> ApplicationError:
    return invalid_case_error(error)


def _report_status(path: Path) -> tuple[str, str]:
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    summary = payload.get("summary", {})
    status = str(summary.get("status", "inconclusive"))
    if status not in {"passed", "success", "failed", "inconclusive", "incomplete", "cancelled", "error"}:
        status = "inconclusive"
    failed = summary.get("failed_steps", 0)
    messages = {
        "passed": "Case passed.",
        "success": "Case passed.",
        "inconclusive": "Case remains unverified.",
        "incomplete": "Case remains unverified.",
        "cancelled": "Case cancelled.",
        "error": "Case encountered an infrastructure error.",
    }
    return status, messages.get(status, f"Case failed with {failed} failed step(s).")


def _best_effort_terminal(run_dir: Path, metadata, status: str) -> None:
    try:
        transition_run(run_dir, metadata, status)
    except Exception:  # noqa: BLE001, S110 - preserve the original execution failure.
        pass


def _raise_source_modified() -> None:
    raise RuntimeError("Case source was modified during testing.")


def _raise_suggestion_not_configured(run_id: str, report_path: Path) -> None:
    raise ApplicationError(
        code=ApplicationErrorCode.CASE_SUGGESTION_FAILED,
        category=ApplicationErrorCategory.INTERNAL,
        message="Case suggestion analysis is not configured.",
        action="Start this operation through a supported FSQ adapter.",
        details={"run_id": run_id, "report_path": str(report_path)},
    )


def _report_step_counts(path: Path) -> RunStepCounts:
    payload = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    summary = payload.get("summary", {})
    if not isinstance(summary, dict):
        return RunStepCounts()
    total = int(summary.get("step_count", summary.get("total_steps", 0)) or 0)
    failed = int(summary.get("failed_steps", 0) or 0)
    return RunStepCounts(total=total, passed=max(0, total - failed), failed=failed)


def _bounded_execution_facts(report: dict[str, object]) -> dict[str, object]:
    facts = {key: _bound_value(report[key]) for key in ("run_id", "summary", "steps", "events") if key in report}
    encoded = json.dumps(facts, ensure_ascii=False, default=str).encode("utf-8")
    if len(encoded) > _MAX_FACT_BYTES:
        facts = {
            "run_id": facts.get("run_id"),
            "summary": facts.get("summary"),
            "truncated": True,
        }
    return facts


def _bound_value(value: object) -> object:
    if isinstance(value, str):
        return value[:_MAX_FACT_STRING]
    if isinstance(value, list):
        return [_bound_value(item) for item in value[:_MAX_FACT_ITEMS]]
    if isinstance(value, dict):
        return {str(key)[:_MAX_FACT_STRING]: _bound_value(item) for key, item in list(value.items())[:_MAX_FACT_ITEMS]}
    if value is None or isinstance(value, bool | int | float):
        return value
    return str(value)[:_MAX_FACT_STRING]


def _write_analysis_artifacts(
    *,
    run_dir: Path,
    source_case: Path,
    parsed_source=None,
    source_platform: str,
    execution_status: str,
    execution_summary: str,
    analysis: CaseSuggestionAnalysis,
) -> tuple[Path, Path | None]:
    candidate_path = None
    candidate_status = "absent"
    candidate_diagnostics = []
    if analysis.candidate_case_yaml is not None:
        proposed_path = run_dir / "candidate.fsq.yaml"
        try:
            candidate = FsqCaseLoader().load_text(analysis.candidate_case_yaml, proposed_path)
            source = parsed_source if parsed_source is not None else FsqCaseLoader().load_case(source_case)
            if candidate.config.platform != source_platform:
                _raise_candidate_platform_mismatch()
            candidate = candidate.model_copy(update={"config": source.config.model_copy(deep=True)})
            content = FsqCaseSerializer(build_capability_registry(platform=source_platform).snapshot()).serialize(candidate).decode("utf-8")
        except (ConfigurationError, ValueError):
            candidate_status = "invalid"
            candidate_diagnostics = [{"code": "case.invalid", "message": "Candidate failed static Case validation."}]
        else:
            _atomic_write(proposed_path, content)
            candidate_path = proposed_path
            candidate_status = "available"
    suggestion_path = run_dir / "case-suggestions.json"
    _atomic_write(
        suggestion_path,
        json.dumps(
            {
                "source_case": source_case.name,
                "source_case_immutable": True,
                "execution_status": execution_status,
                "execution_summary": execution_summary,
                "analysis_summary": analysis.summary,
                "suggestions": [dict(item) for item in analysis.suggestions],
                "candidate_case_path": candidate_path.name if candidate_path else None,
                "candidate_case_status": candidate_status,
                "candidate_diagnostics": candidate_diagnostics,
            },
            indent=2,
            ensure_ascii=False,
        ),
    )
    return suggestion_path, candidate_path


def _raise_candidate_platform_mismatch() -> None:
    raise ValueError("Candidate platform mismatch.")


def _validate_candidate(content: str, destination: Path, source_platform: str) -> None:
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary_directory:
        temporary_path = Path(temporary_directory) / destination.name
        temporary_path.write_text(content, encoding="utf-8")
        candidate = FsqCaseLoader().load_case(temporary_path)
    if candidate.config.platform != source_platform:
        raise ValueError("Candidate Case platform does not match the source Case.")


def _atomic_write(path: Path, content: str) -> None:
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False) as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
