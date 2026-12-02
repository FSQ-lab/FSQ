# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Publish an attached Windows Sandbox recording from its harvested Run."""

import filecmp
import json
import re
from pathlib import Path, PureWindowsPath
from typing import Literal

from fsq_agent.application import CaseSaveRequest, save_recorded_case
from fsq_agent.case_dsl import FSQ_CASE_SUFFIX
from fsq_agent.execution import RecordingService, RunLifecycleService, load_run_metadata
from fsq_agent.models import ConfigurationError, ReportGenerationError
from fsq_agent.report import RunReportService

from ._wsb_workspace import _check_roots, _directory, _file

_PublicationOutcome = Literal["created", "unchanged", "conflict", "failed", "uncertain"]
_PUBLICATION_ERRORS = (ConfigurationError, OSError, ReportGenerationError, ValueError)
_RUN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,59}-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")


def publish_sandbox_case(*, host_workspace: Path, staged_workspace: Path, terminal_record: dict[str, object], case_name: str | None = None) -> int:
    """Set the host terminal publication result after verified quiescence and harvest."""
    payload = terminal_record.get("result")
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return 0
    if payload.get("candidate_case_path") is None and payload.get("published_case_path") is None and payload.get("publication_outcome") in ("not_requested", "failed"):
        return 0

    run_dir = None
    try:
        run_dir, staged_run = _validated_run(host_workspace, staged_workspace, payload.get("run_id"))
        request = _publication_request(host_workspace, run_dir, staged_run, payload, case_name)
    except _PUBLICATION_ERRORS:
        return _finish_publication(payload, run_dir, "failed")

    try:
        saved = save_recorded_case(request)
    except _PUBLICATION_ERRORS:
        return _finish_publication(payload, run_dir, "uncertain")
    # The publisher can fail after attempting the atomic create, e.g. while appending success lineage.
    return _finish_publication(payload, run_dir, "uncertain" if saved.outcome == "failed" else saved.outcome, saved.path)


def _matched_file(run: Path, staged_run: Path, name: str) -> Path:
    host, staged = run / name, staged_run / name
    if not _file(host) or not _file(staged) or not filecmp.cmp(host, staged, shallow=False):
        raise ValueError("The harvested Run does not match the current Windows Sandbox invocation.")
    return host


def _validated_run(host_workspace: Path, staged_workspace: Path, run_id: object) -> tuple[Path, Path]:
    _check_roots(staged_workspace, host_workspace)
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid Windows Sandbox Run identity.")
    relative = Path(".fsq") / "runs" / "windows" / run_id
    host_run, staged_run = host_workspace / relative, staged_workspace / relative
    for name in ("run.json", "execution-result.json", "lineage.jsonl"):
        _matched_file(host_run, staged_run, name)
    metadata = load_run_metadata(host_run)
    frozen = RunLifecycleService.load_result(host_run)
    if (
        (metadata.run_id, metadata.platform, metadata.mode, metadata.status) != (run_id, "windows", "explore", "success")
        or (frozen.run_id, frozen.platform, frozen.mode, frozen.outcome) != (run_id, "windows", "explore", "success")
        or metadata.provenance.get("sandbox_reused") is not True
        or metadata.artifacts.candidate_case != "recorded.fsq.yaml"
        or metadata.processing.get("publication", {}).get("status") != "not_requested"
    ):
        raise ValueError("Invalid Windows Sandbox recording Run.")
    return host_run, staged_run


def _publication_request(host_workspace: Path, run: Path, staged_run: Path, payload: dict[str, object], explicit_name: str | None) -> CaseSaveRequest:
    candidate = _matched_file(run, staged_run, "recorded.fsq.yaml")
    candidate_claim = payload.get("candidate_case_path")
    name = payload.get("case_name")
    if (
        not isinstance(candidate_claim, str)
        or Path(candidate_claim) != candidate
        or not isinstance(name, str)
        or RecordingService.validate_case_name(name) != name
        or (explicit_name is not None and RecordingService.validate_case_name(explicit_name) != name)
        or payload.get("publication_outcome") != "not_requested"
        or payload.get("published_case_path") is not None
    ):
        raise ValueError("Invalid deferred Windows Sandbox publication.")
    recording_path = _matched_file(run, staged_run, "recording.json")
    recording = json.loads(RunReportService.read_fact_bytes(recording_path))
    if (
        not isinstance(recording, dict)
        or recording.get("status") != "recorded"
        or recording.get("source_run_id") != run.name
        or recording.get("source_status") != "success"
        or recording.get("case_name") != name
        or recording.get("validation_status") != "passed"
        or recording.get("draft") is not False
        or recording.get("publication_status") != "not_requested"
        or recording.get("publication_outcome") != "not_requested"
        or recording.get("published_case_path") is not None
        or not isinstance(recording.get("command_mapping"), list)
        or any(not isinstance(item, dict) for item in recording["command_mapping"])
    ):
        raise ValueError("Invalid Windows Sandbox recording manifest.")
    destination_dir = host_workspace / "cases" / "windows"
    filename = name + FSQ_CASE_SUFFIX
    if PureWindowsPath(filename).is_reserved():
        raise ValueError("Invalid Windows Sandbox publication filename.")
    _file(destination_dir / filename)  # Reject a redirected directory or non-regular existing destination.
    _directory(run / "saved-cases")
    return CaseSaveRequest(candidate_path=candidate, destination_directory=destination_dir, platform="windows", case_name=name)


def _finish_publication(payload: dict[str, object], run: Path | None, outcome: _PublicationOutcome, path: Path | None = None) -> int:
    if run is not None:
        try:
            recorded = _file(run / "lineage.jsonl")
            if recorded:
                RunLifecycleService.append_lineage(
                    run,
                    {
                        "kind": "case_publication",
                        "authority": "windows_sandbox_host",
                        "originating_run_id": run.name,
                        "publication_outcome": outcome,
                    },
                )
        except (OSError, ValueError):
            recorded = False
        if not recorded:
            _append_warning(payload, "case.publication_outcome_unavailable")
    payload["publication_outcome"] = "failed" if outcome == "uncertain" else outcome
    payload["published_case_path"] = str(path) if path is not None else None
    if outcome not in {"created", "unchanged"}:
        _append_warning(payload, f"case.publication_{outcome}")
    return int(outcome == "conflict")


def _append_warning(payload: dict[str, object], warning: str) -> None:
    warnings = payload.get("warnings")
    payload["warnings"] = [*(warnings if isinstance(warnings, list) else ()), warning]
