# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fsq_agent.application._result_summary import _safe_encoded_values, _safe_text
from fsq_agent.application.contracts.shared import ApplicationError, ApplicationErrorCode
from fsq_agent.application.contracts.workspace import QuickTestDiagnosis, QuickTestDiagnosisStage
from fsq_agent.execution import RunLifecycleService

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

_MAX_SUMMARY_CHARS = 1800
_MAX_SCREENSHOTS = 6
_MAX_RUNTIME_ERRORS = 12


def sanitize_diagnosis_text(text: str, *, secrets: Iterable[str | None] = (), max_chars: int = _MAX_SUMMARY_CHARS) -> str:
    cleaned = _safe_text(str(text or ""), tuple(secrets))
    cleaned = "".join(ch if (ord(ch) >= 32 or ch in ("\n", "\t")) and ord(ch) != 127 else " " for ch in cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned or "Quick Test did not pass."


def _sanitize_runtime_error_entry(entry: Mapping[str, Any], *, secrets: tuple[str | None, ...]) -> dict[str, Any]:
    safe_obj = RunLifecycleService.safe_value(dict(entry), secrets)
    safe_obj = _safe_encoded_values(safe_obj, secrets)
    if not isinstance(safe_obj, dict):
        return {"message": sanitize_diagnosis_text(str(safe_obj), secrets=secrets, max_chars=512)}
    bounded: dict[str, Any] = {}
    for key, value in list(safe_obj.items())[:16]:
        if isinstance(value, str):
            bounded[str(key)] = sanitize_diagnosis_text(value, secrets=secrets, max_chars=512)
        elif isinstance(value, (int, float, bool)) or value is None:
            bounded[str(key)] = value
        elif isinstance(value, list):
            bounded[str(key)] = [sanitize_diagnosis_text(str(item), secrets=secrets, max_chars=256) if isinstance(item, str) else item for item in value[:8]]
        elif isinstance(value, dict):
            bounded[str(key)] = {str(k): sanitize_diagnosis_text(str(v), secrets=secrets, max_chars=256) if isinstance(v, str) else v for k, v in list(value.items())[:8]}
        else:
            bounded[str(key)] = sanitize_diagnosis_text(str(value), secrets=secrets, max_chars=256)
    return bounded


def _extract_run_artifacts_facts(
    *,
    execution_result_path: Path | None,
    evidence_manifest_path: Path | None,
    secrets: tuple[str | None, ...],
) -> tuple[int | None, list[str], list[dict[str, Any]], str | None]:
    failed_step: int | None = None
    screenshots: list[str] = []
    runtime_errors: list[dict[str, Any]] = []
    failure_category: str | None = None

    if execution_result_path is not None and execution_result_path.is_file():
        try:
            raw_exec = json.loads(execution_result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_exec = None
        if isinstance(raw_exec, dict):
            cat = raw_exec.get("failure_category") or raw_exec.get("error_category")
            if isinstance(cat, str) and cat.strip():
                failure_category = cat.strip()[:128]
            steps = raw_exec.get("steps")
            if isinstance(steps, list):
                for idx, step in enumerate(steps):
                    if not isinstance(step, dict):
                        continue
                    step_status = str(step.get("status") or "").lower()
                    if step_status in {"failed", "error", "inconclusive", "timeout"}:
                        if failed_step is None:
                            step_index = step.get("index")
                            failed_step = step_index if isinstance(step_index, int) and step_index >= 0 else idx
                        err_entry: dict[str, Any] = {"step": failed_step, "status": step_status}
                        for key in ("action", "capability", "error", "error_code", "message", "reason"):
                            if step.get(key) is not None:
                                err_entry[key] = step[key]
                        runtime_errors.append(_sanitize_runtime_error_entry(err_entry, secrets=secrets))
                        if len(runtime_errors) >= _MAX_RUNTIME_ERRORS:
                            break
            exec_errors = raw_exec.get("errors")
            if isinstance(exec_errors, list):
                for err in exec_errors:
                    if len(runtime_errors) >= _MAX_RUNTIME_ERRORS:
                        break
                    if isinstance(err, dict):
                        runtime_errors.append(_sanitize_runtime_error_entry(err, secrets=secrets))
                    elif isinstance(err, str) and err.strip():
                        runtime_errors.append({"message": sanitize_diagnosis_text(err, secrets=secrets, max_chars=512)})

    if evidence_manifest_path is not None and evidence_manifest_path.is_file():
        run_dir = evidence_manifest_path.parent
        try:
            raw_manifest = json.loads(evidence_manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_manifest = None
        if isinstance(raw_manifest, dict):
            artifacts = raw_manifest.get("artifacts")
            if isinstance(artifacts, list):
                for item in artifacts:
                    if not isinstance(item, dict):
                        continue
                    kind = str(item.get("kind") or item.get("artifact_type") or "").lower()
                    rel_path = item.get("relative_path") or item.get("path")
                    if not isinstance(rel_path, str) or not rel_path.strip():
                        continue
                    if "screenshot" in kind or rel_path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                        candidate = (run_dir / rel_path).resolve(strict=False)
                        if candidate.is_relative_to(run_dir.resolve(strict=False)):
                            resolved_str = str(candidate)
                            if resolved_str not in screenshots:
                                screenshots.append(resolved_str)
                                if len(screenshots) >= _MAX_SCREENSHOTS:
                                    break

    return failed_step, screenshots, runtime_errors, failure_category


def build_quick_test_run_diagnosis(
    *,
    status: str,
    summary: str,
    save_case_outcome: str | None = None,
    verification_status: str | None = None,
    execution_result_path: Path | None = None,
    evidence_manifest_path: Path | None = None,
    repro_case_path: Path | None = None,
    report_path: Path | None = None,
    warnings: Iterable[str] = (),
    secrets: Iterable[str | None] = (),
) -> QuickTestDiagnosis | None:
    save_failed = save_case_outcome in {"conflict", "naming_failed", "failed"}
    if status == "success" and not save_failed:
        return None
    secret_tuple = tuple(secrets)
    failed_step, screenshots, runtime_errors, extracted_category = _extract_run_artifacts_facts(
        execution_result_path=execution_result_path,
        evidence_manifest_path=evidence_manifest_path,
        secrets=secret_tuple,
    )
    stage: QuickTestDiagnosisStage
    failure_category: str
    if status == "success" and save_failed:
        stage = "save_case"
        failure_category = f"save_case.{save_case_outcome}"
        if not runtime_errors:
            for item in list(warnings)[:_MAX_RUNTIME_ERRORS]:
                runtime_errors.append({"warning": sanitize_diagnosis_text(item, secrets=secret_tuple, max_chars=512)})
    elif verification_status in {"failed", "inconclusive"} and status in {"failed", "inconclusive"} and failed_step is None:
        stage = "verification"
        failure_category = extracted_category or f"verification.{verification_status}"
    else:
        stage = "execution"
        failure_category = extracted_category or f"execution.{status}"

    return QuickTestDiagnosis(
        stage=stage,
        failure_category=failure_category[:128],
        failed_step=failed_step,
        summary=sanitize_diagnosis_text(summary, secrets=secret_tuple),
        key_screenshots=screenshots,
        runtime_errors=runtime_errors,
        repro_case_path=str(repro_case_path) if repro_case_path is not None else None,
        report_path=str(report_path) if report_path is not None else None,
    )


def build_quick_test_error_diagnosis(
    error: ApplicationError,
    *,
    secrets: Iterable[str | None] = (),
) -> QuickTestDiagnosis:
    secret_tuple = tuple(secrets)
    details = error.details if isinstance(error.details, dict) else {}
    raw_stage = str(details.get("stage") or "").strip().lower()
    stage: QuickTestDiagnosisStage
    if raw_stage == "sandbox_setup":
        stage = "sandbox_setup"
    elif raw_stage in {"save_case", "save"} or error.code == ApplicationErrorCode.QUICK_TEST_CASE_NAMING_FAILED:
        stage = "save_case"
    elif raw_stage in {"execution", "execution_start", "guest_exec", "guest_timeout", "guest_result"} or error.code in {
        ApplicationErrorCode.RUN_EXECUTION_FAILED,
        ApplicationErrorCode.RUN_CANCELLED,
    }:
        stage = "execution"
    elif raw_stage == "verification":
        stage = "verification"
    else:
        stage = "preparation"

    runtime_error: dict[str, Any] = {
        "code": error.code.value,
        "category": error.category.value,
    }
    for key in (
        "stage",
        "reason",
        "exit_code",
        "command_index",
        "timeout_seconds",
        "stderr_excerpt",
        "exception_type",
        "guest_exception_type",
        "bootstrap_exception_type",
        "wsb_exit_code",
        "exec_exit_code",
        "guest_exit_code",
        "target_name",
    ):
        if key in details and details[key] is not None:
            runtime_error[key] = details[key]

    repro_path = details.get("candidate_case_path") or details.get("repro_case_path")
    report_path = details.get("report_path")
    return QuickTestDiagnosis(
        stage=stage,
        failure_category=error.code.value[:128],
        failed_step=details.get("failed_step") if isinstance(details.get("failed_step"), int) and details["failed_step"] >= 0 else None,
        summary=sanitize_diagnosis_text(error.message, secrets=secret_tuple),
        key_screenshots=[],
        runtime_errors=[_sanitize_runtime_error_entry(runtime_error, secrets=secret_tuple)],
        repro_case_path=sanitize_diagnosis_text(str(repro_path), secrets=secret_tuple, max_chars=512) if repro_path is not None else None,
        report_path=sanitize_diagnosis_text(str(report_path), secrets=secret_tuple, max_chars=512) if report_path is not None else None,
    )
