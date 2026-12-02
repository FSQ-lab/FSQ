# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from fsq_agent.adapters.cli import _windows_sandbox as runner
from fsq_agent.adapters.cli._wsb_case_publication import publish_sandbox_case
from fsq_agent.config import Settings
from fsq_agent.execution import RecordingService, RunLifecycleService, RunSource, allocate_run, sandbox_run_provenance
from fsq_agent.models import EvidenceBundle, HarnessSettings, ReportArtifact, RunEvent, Task, TaskResult, VerificationResult
from fsq_agent.report import RunReportService


@pytest.fixture
def harvested_run(tmp_path: Path, request: pytest.FixtureRequest):
    case_name = getattr(request, "param", "wait-case")
    settings = Settings(harness=HarnessSettings(platform="windows"))
    workspace = tmp_path / "workspace"
    staged_workspace = tmp_path / "staging"
    settings.workspace.root_dir = staged_workspace
    settings.output.runs_dir = staged_workspace / ".fsq" / "runs" / "windows"
    settings.cases.dir = staged_workspace / "cases" / "windows"
    with sandbox_run_provenance(True):
        metadata = allocate_run(
            workspace=staged_workspace,
            workspace_name="workspace",
            platform="windows",
            mode="explore",
            source_id="wait",
            source=RunSource(kind="goal", goal_summary="Wait"),
        )
    run_id = metadata.run_id
    staged_run = settings.output.runs_dir / run_id
    verification = VerificationResult(status="success", summary="Wait completed.")
    frozen = RunLifecycleService.freeze(
        staged_run,
        metadata,
        bundle=EvidenceBundle(run_id=run_id, bundle_id=run_id, completeness="complete"),
        verification=verification,
        status="success",
    )
    report = staged_run / "report.md"
    report.write_text(verification.summary, encoding="utf-8")
    task = Task(id="wait", description="Wait", planning_reference_kind="goal", planning_reference_text="Wait")
    result = TaskResult(task_id=task.id, status=frozen.outcome, steps=[], verification=verification, report=ReportArtifact(run_id=run_id, path=report))
    event = RunEvent(
        run_id=run_id,
        task_id=task.id,
        type="tool_call_completed",
        title="Wait completed",
        tool_name="wait_ms",
        payload={"tool_origin": "common", "replay": {"kind": "fsq_command", "alias": "waitMs"}, "duration_ms": 1},
    )
    (staged_run / "events.jsonl").write_text(event.model_dump_json() + "\n", encoding="utf-8")
    recording = RecordingService().record(run_dir=staged_run, task=task, result=result, settings=settings, publication_directory=None, case_name=case_name)
    assert recording.status == "recorded"
    assert recording.recorded_case_path is not None
    assert recording.published_case_path is None
    RunLifecycleService.finalize(
        staged_run,
        metadata,
        execution_result=frozen,
        processing={"recording": {"status": "success"}, "publication": {"status": recording.publication_status, "errors": list(recording.publication_errors)}},
    )
    run = workspace / staged_run.relative_to(staged_workspace)
    shutil.copytree(staged_run, run)
    terminal = {
        "type": "result",
        "result": {
            "run_id": run_id,
            "task_id": "wait",
            "status": "success",
            "candidate_case_path": str(run / recording.recorded_case_path.name),
            "report_path": str(run / report.name),
            "case_name": recording.case_name,
            "published_case_path": None,
            "publication_outcome": "not_requested",
            "warnings": ["original-warning"],
        },
    }
    return workspace, staged_workspace, run, terminal


def test_host_conflict_preserves_guest_execution_and_reports_no_saved_case(harvested_run) -> None:
    workspace, stage, run, terminal = harvested_run
    destination = workspace / "cases" / "windows" / "wait-case.fsq.yaml"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"competing user Case")
    sources = ("run.json", "execution-result.json", "recording.json", "recorded.fsq.yaml", "report.md")
    before = {name: (run / name).read_bytes() for name in sources}

    assert publish_sandbox_case(host_workspace=workspace, staged_workspace=stage, terminal_record=terminal, case_name="wait-case") == 1
    assert destination.read_bytes() == b"competing user Case"
    assert {name: (run / name).read_bytes() for name in sources} == before
    result = terminal["result"]
    assert result["status"] == "success"
    assert result["candidate_case_path"] == str(run / "recorded.fsq.yaml")
    assert result["report_path"] == str(run / "report.md")
    assert result["publication_outcome"] == "conflict"
    assert result["published_case_path"] is None
    assert result["warnings"] == ["original-warning", "case.publication_conflict"]

    report = RunReportService().project(run)
    assert report.run["status"] == "success"
    relations = report.lineage["relations"]
    assert relations[-1]["kind"] == "case_publication"
    assert relations[-1]["originating_run_id"] == run.name
    assert relations[-1]["publication_outcome"] == "conflict"
    assert all("saved_case_path" not in relation for relation in relations)
    assert not (run / "saved-cases").exists()


def test_host_publishes_through_validated_serializer_and_saved_lineage(harvested_run) -> None:
    workspace, stage, run, terminal = harvested_run
    assert publish_sandbox_case(host_workspace=workspace, staged_workspace=stage, terminal_record=terminal) == 0

    destination = workspace / "cases" / "windows" / "wait-case.fsq.yaml"
    assert terminal["result"]["published_case_path"] == str(destination)
    assert terminal["result"]["publication_outcome"] == "created"
    assert destination.read_bytes() == (run / "recorded.fsq.yaml").read_bytes()
    relations = RunReportService().project(run).lineage["relations"]
    saved = next(relation for relation in relations if relation.get("saved_case_path") == destination.name)
    assert (run / saved["saved_snapshot_path"]).read_bytes() == destination.read_bytes()
    assert relations[-1]["publication_outcome"] == "created"


@pytest.mark.parametrize("harvested_run", ["Ё"], indirect=True)
def test_host_reads_utf8_recording_under_a_cp1252_default(harvested_run, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, stage, run, terminal = harvested_run
    manifest = run / "recording.json"
    read_text = Path.read_text

    def read_with_host_default(path, encoding=None, errors=None):
        if path == manifest and encoding is None:
            encoding = "cp1252"
        return read_text(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_with_host_default)
    assert publish_sandbox_case(host_workspace=workspace, staged_workspace=stage, terminal_record=terminal) == 0
    assert terminal["result"]["publication_outcome"] == "created"
    assert (workspace / "cases" / "windows" / "Ё.fsq.yaml").is_file()


@pytest.mark.parametrize("conflict", [False, True])
def test_attached_case_publication_survives_interrupt_after_success(harvested_run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool) -> None:
    workspace, stage, run, terminal = harvested_run
    relative = run.relative_to(workspace)
    shutil.rmtree(run)
    config = workspace / runner.WINDOWS_CONFIG
    config.parent.mkdir(parents=True)
    config.write_text("root_path: workspace\n", encoding="utf-8")
    destination = workspace / "cases" / "windows" / "wait-case.fsq.yaml"
    if conflict:
        destination.parent.mkdir(parents=True)
        destination.write_bytes(b"existing Case")
    staging = tmp_path / "lease"
    invocation_root = staging / "control" / "runs"
    invocation_root.mkdir(parents=True)
    lease = SimpleNamespace(staging_dir=staging, wsb_id="managed", mounts=())
    slot = SimpleNamespace(finish=lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "_discover_python_mounts", lambda: (tmp_path, (), None))
    monkeypatch.setattr(runner, "_ensure_warm_runtime", lambda *args: None)

    def finished_guest(*args, **kwargs):
        invocation = next(invocation_root.iterdir())
        shutil.copytree(stage / relative, staging / "case-workspace" / relative)
        (invocation / "guest_stdout.jsonl").write_text(json.dumps(terminal) + "\n", encoding="utf-8")
        (invocation / "exit_code.txt").write_text("130", encoding="ascii")
        (invocation / "cleanup.marker").touch()
        (invocation / "done.marker").touch()
        return SimpleNamespace(poll=lambda: 130, wait=lambda timeout: 130)

    monkeypatch.setattr(runner.subprocess, "Popen", finished_guest)
    spec = runner.SandboxCommandSpec("case_create", workspace, "json", True, goal="Wait", cli_wsb=True)
    outcome = runner._execute_attached(
        spec,
        Path("wsb.exe"),
        slot,
        lease,
        host_user_root=tmp_path / "user",
        host_mount_root=workspace,
        workspace_name="workspace",
        guest_app=None,
        event_callback=None,
        cancel_check=None,
        timeout_seconds=5,
    )
    assert outcome.exit_code == int(conflict)
    assert outcome.terminal_record["result"]["status"] == "success"
    assert outcome.terminal_record["result"]["publication_outcome"] == ("conflict" if conflict else "created")
    assert (run / "recorded.fsq.yaml").is_file()
    if conflict:
        assert destination.read_bytes() == b"existing Case"
    else:
        assert destination.is_file()
    assert RunReportService().project(run).lineage["relations"][-1]["publication_outcome"] == ("conflict" if conflict else "created")


@pytest.mark.parametrize("invalid", ["draft", "wrong_candidate_path", "guest_publication", "wrong_case_name", "changed_candidate"])
def test_host_does_not_publish_unvalidated_identity(harvested_run, invalid: str) -> None:
    workspace, stage, run, terminal = harvested_run
    if invalid == "draft":
        recording_path = run / "recording.json"
        recording = json.loads(recording_path.read_text(encoding="utf-8"))
        contents = json.dumps({**recording, "draft": True})
        recording_path.write_text(contents, encoding="utf-8")
        (stage / recording_path.relative_to(workspace)).write_text(contents, encoding="utf-8")
    elif invalid == "wrong_candidate_path":
        terminal["result"]["candidate_case_path"] = str(workspace / "foreign.fsq.yaml")
    elif invalid == "guest_publication":
        terminal["result"]["publication_outcome"] = "created"
        terminal["result"]["published_case_path"] = str(workspace / "guest-only.fsq.yaml")
    elif invalid == "changed_candidate":
        (run / "recorded.fsq.yaml").write_text("different bytes", encoding="utf-8")
    else:
        terminal["result"]["case_name"] = "other-name"

    assert publish_sandbox_case(host_workspace=workspace, staged_workspace=stage, terminal_record=terminal, case_name="wait-case") == 0
    assert not (workspace / "cases").exists()
    assert terminal["result"]["published_case_path"] is None
    assert terminal["result"]["publication_outcome"] == "failed"
    relations = RunReportService().project(run).lineage["relations"]
    assert relations[-1]["kind"] == "case_publication"
    assert relations[-1]["publication_outcome"] == "failed"
    assert all("saved_case_path" not in relation for relation in relations)


def test_host_does_not_modify_a_run_outside_the_invocation(harvested_run) -> None:
    workspace, stage, run, terminal = harvested_run
    shutil.rmtree(stage / run.relative_to(workspace))
    lineage = run / "lineage.jsonl"
    before = lineage.read_bytes()

    assert publish_sandbox_case(host_workspace=workspace, staged_workspace=stage, terminal_record=terminal) == 0
    assert not (workspace / "cases").exists()
    assert terminal["result"]["published_case_path"] is None
    assert lineage.read_bytes() == before


def test_host_persists_uncertainty_when_publication_cannot_be_confirmed(harvested_run, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace, stage, run, terminal = harvested_run

    def lose_publication_result(_request):
        raise OSError("diagnostic not safe for output")

    monkeypatch.setattr("fsq_agent.adapters.cli._wsb_case_publication.save_recorded_case", lose_publication_result)
    assert publish_sandbox_case(host_workspace=workspace, staged_workspace=stage, terminal_record=terminal) == 0
    assert terminal["result"]["publication_outcome"] == "failed"
    assert terminal["result"]["warnings"][-1] == "case.publication_uncertain"
    relations = RunReportService().project(run).lineage["relations"]
    assert relations[-1]["publication_outcome"] == "uncertain"
    assert "diagnostic" not in json.dumps(relations)
