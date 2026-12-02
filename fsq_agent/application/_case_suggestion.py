# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import json
import os
import tempfile
from pathlib import Path

from fsq_agent._capability_bootstrap import build_capability_registry
from fsq_agent.ai_services import CaseSuggestionAnalysis, build_case_suggestion_analyzer
from fsq_agent.case_dsl import FsqCaseLoader, FsqCaseSerializer
from fsq_agent.config import Settings, refresh_provider_settings
from fsq_agent.models import ConfigurationError, FsqCase

_MAX_FACT_ITEMS = 100
_MAX_FACT_STRING = 2_000
_MAX_FACT_BYTES = 200_000


def suggest_case(
    *,
    case_path: Path,
    case: FsqCase,
    run_dir: Path,
    report_path: Path,
    settings: Settings,
    status: str,
    summary: str,
    warnings: list[str],
) -> tuple[Path | None, Path | None]:
    suggestion_path = None
    candidate_case_path = None
    try:
        report = json.loads(report_path.with_suffix(".json").read_text(encoding="utf-8"))
        if report_path.name == "execution-result.json":
            report = {"run_id": report["run_id"], "summary": {"status": report["outcome"], "message": report["summary"]}}
        settings = refresh_provider_settings(settings, settings.agent_runtime.user_config_root, initialize_missing=False)
        analysis = build_case_suggestion_analyzer(settings).analyze(
            parsed_case={"config": case.config.model_dump(mode="json", by_alias=True), "commands": case.commands},
            execution_report=_bounded_execution_facts(report),
        )
        suggestion_path, candidate_case_path = _write_analysis_artifacts(
            run_dir=run_dir,
            source_case=case_path,
            parsed_source=case,
            execution_status="passed" if status == "success" else status,
            execution_summary=summary,
            analysis=analysis,
        )
        processing = {"status": "success", "path": suggestion_path.name}
        if candidate_case_path is not None:
            processing["candidate_case_path"] = candidate_case_path.name
        elif analysis.candidate_case_yaml is not None:
            warnings.append("case.suggestion_candidate_invalid: proposed Case failed static validation; the execution result is preserved.")
    except (asyncio.CancelledError, KeyboardInterrupt) as exc:
        processing = {"status": "cancelled", "code": "case.suggestion_cancelled", "error_type": type(exc).__name__}
        warnings.append("case.suggestion_cancelled: analysis interrupted; the completed execution is preserved.")
    except Exception as exc:  # noqa: BLE001 - suggestion failure cannot replace execution truth.
        processing = {"status": "failed", "code": "case.suggestion_failed", "error_type": type(exc).__name__}
        warnings.append("case.suggestion_failed: analysis failed; the execution result is preserved.")
    try:
        _atomic_write(run_dir / "suggestion-processing.json", json.dumps({"suggestion": processing}))
    except OSError:
        warnings.append("case.suggestion_failed: analysis status could not be persisted; execution result is preserved.")
    return suggestion_path, candidate_case_path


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


def _serialize_candidate(yaml_source: str, destination: Path, source: FsqCase) -> str:
    candidate = FsqCaseLoader().load_text(yaml_source, destination)
    platform = source.config.platform
    if candidate.config.platform != platform:
        raise ValueError("Candidate platform mismatch.")
    candidate = candidate.model_copy(update={"config": source.config})
    return FsqCaseSerializer(build_capability_registry(platform=platform).snapshot()).serialize(candidate).decode("utf-8")


def _write_analysis_artifacts(
    *,
    run_dir: Path,
    source_case: Path,
    parsed_source: FsqCase,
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
            content = _serialize_candidate(analysis.candidate_case_yaml, proposed_path, parsed_source)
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
