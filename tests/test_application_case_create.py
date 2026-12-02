# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fsq_agent.application import ApplicationError, ApplicationErrorCode, CaseCreateRequest, create_case
from fsq_agent.config import Settings
from fsq_agent.execution import DynamicExecutionResult, RecordingResult
from fsq_agent.models import DynamicAgentOutcome, ReportArtifact, RunEvent, Task, TaskResult, VerificationResult


class _FakeAgent:
    def __init__(self, result: TaskResult) -> None:
        self.result = result
        self.task: Task | None = None
        self.run_id: str | None = None

    async def run_in_context(self, task: Task, context, event_sink=None, **execution_context) -> DynamicAgentOutcome:
        self.task = task
        self.run_id = context.run_id
        from fsq_agent.models import ExecutableStep, RunnerEvent, RunnerStepResult

        sink = execution_context["evidence_sink"]
        step = sink.allocate_step_identity(ExecutableStep(step_id="observed", action_name="observe", kind="observation", params={}))
        sink.record_event(
            RunnerEvent(
                run_id=context.run_id, event_type="step_start", step_id=step.step_id, source_step_id=step.source_step_id, step_execution_id=step.step_execution_id, invocation_path=step.invocation_path
            )
        )
        sink.record_step_result(
            RunnerStepResult(step_id=step.step_id, source_step_id=step.source_step_id, step_execution_id=step.step_execution_id, invocation_path=step.invocation_path, status="passed")
        )
        return DynamicAgentOutcome(task=task, steps=self.result.steps, verification=self.result.verification, duration_ms=1)


def _settings(root: Path) -> Settings:
    settings = Settings()
    settings.workspace.root_dir = root
    settings.harness.platform = "web"
    settings.output.runs_dir = root / "runs"
    return settings


def _task_result(tmp_path: Path) -> TaskResult:
    return TaskResult(
        task_id="verify-product-search",
        status="success",
        steps=[],
        verification=VerificationResult(status="success", summary="Search works."),
        report=ReportArtifact(run_id="run-1", path=tmp_path / "runs" / "run-1" / "report.md"),
    )


@pytest.mark.asyncio
async def test_create_case_builds_goal_task_and_delegates_to_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path
    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda _request: type("Workspace", (), {"workspace": workspace})())
    settings = _settings(tmp_path)
    loaded: list[tuple[str, Path]] = []
    agent = _FakeAgent(_task_result(tmp_path))

    result = await create_case(
        CaseCreateRequest(current_directory=tmp_path, platform="web", goal="  Verify   product search  "),
        settings_loader=lambda path, platform: loaded.append((platform, path)) or settings,
        agent_factory=lambda value: agent if value is settings else None,
    )

    assert loaded == [("web", workspace.resolve())]
    assert agent.task is not None
    assert agent.task.id == "verify-product-search"
    assert agent.task.name == "Verify product search"
    assert agent.task.planning_reference_kind == "goal"
    assert agent.task.planning_reference_text == "Verify product search"
    assert result.run_id == agent.run_id
    assert result.run_id.startswith("verify-product-search-")
    assert result.status == "success"
    assert result.report_path.parent == tmp_path / "runs" / result.run_id
    assert result.candidate_case_path is None


@pytest.mark.asyncio
async def test_create_case_forwards_progress_and_publishes_only_frozen_completion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda _request: type("Workspace", (), {"workspace": tmp_path.resolve()})())

    class ProgressAgent(_FakeAgent):
        async def run_in_context(self, task, context, event_sink=None, **execution_context):
            event_sink(RunEvent(run_id=context.run_id, task_id=task.id, type="planning_started", title="Planning", sequence=1))
            event_sink(RunEvent(run_id=context.run_id, task_id=task.id, type="run_completed", title="Candidate", message="Unreconciled", sequence=2))
            return await super().run_in_context(task, context, event_sink, **execution_context)

    agent = ProgressAgent(_task_result(tmp_path))
    events: list[RunEvent] = []
    settings = Settings()
    settings.workspace.root_dir = tmp_path
    settings.output.runs_dir = tmp_path / "runs"

    def sink(event: RunEvent) -> None:
        if event.type == "run_completed":
            assert (settings.output.runs_dir / event.run_id / "execution-result.json").is_file()
        events.append(event)

    result = await create_case(
        CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Verify product search"),
        event_sink=sink,
        settings_loader=lambda _platform, _path: settings,
        agent_factory=lambda _settings: agent,
    )

    progress, terminal = events
    assert progress.type == "planning_started"
    assert terminal.type == "run_completed"
    assert terminal.run_id == result.run_id
    assert terminal.payload["status"] == result.status
    assert terminal.message == result.summary == "Search works."


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_create_case_defers_only_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deferred: bool) -> None:
    from fsq_agent._capability_bootstrap import build_capability_registry
    from fsq_agent.core import ArtifactStore, HarnessFactory, StepRunner
    from fsq_agent.models import ExecutableStep, PostActionDelaySettings

    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda _request: SimpleNamespace(workspace=tmp_path))
    settings = _settings(tmp_path)
    settings.cases.dir = tmp_path / "cases" / "web"

    class WaitAgent:
        async def run_in_context(self, task, context, event_sink=None, *, evidence_sink, cancellation_check=None):
            harness = HarnessFactory().create_harness(platform="web", harness_settings=settings.harness, artifact_store=ArtifactStore(context.run_dir))
            try:
                runner = StepRunner(
                    harness,
                    capability_registry=build_capability_registry(platform="web"),
                    evidence_sink=evidence_sink,
                    post_action_delay_seconds=PostActionDelaySettings(platform=0, common=0),
                )
                step = ExecutableStep(step_id="wait", kind="action", action_name="waitMs", params={"duration_ms": 1})
                assert runner.run_step(context.run_id, step).status == "passed"
                return DynamicAgentOutcome(task=task, steps=[], verification=VerificationResult(status="success", summary="Wait completed."))
            finally:
                harness.close()

    result = await create_case(
        CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Wait", case_name="wait-case"),
        settings_loader=lambda _path, _platform: settings,
        agent_factory=lambda _settings: WaitAgent(),
        **({"defer_publication": True} if deferred else {}),
    )

    run = settings.output.runs_dir / result.run_id
    recorded_case = run / "recorded.fsq.yaml"
    destination = settings.cases.dir / "wait-case.fsq.yaml"
    assert result.status == "success"
    assert result.case_name == "wait-case"
    assert result.candidate_case_path == recorded_case
    assert recorded_case.is_file()
    assert result.report_path.is_file()
    recording = json.loads((run / "recording.json").read_text(encoding="utf-8"))
    assert recording["validation_status"] == "passed"
    assert recording["draft"] is False
    metadata = json.loads((run / "run.json").read_text(encoding="utf-8"))
    lineage = [json.loads(line) for line in (run / "lineage.jsonl").read_text(encoding="utf-8").splitlines()]
    if deferred:
        assert result.publication_outcome == recording["publication_outcome"] == "not_requested"
        assert metadata["processing"]["publication"] == {"status": "not_requested", "errors": []}
        assert result.published_case_path is None
        assert not destination.exists()
        assert not (run / "saved-cases").exists()
        assert all("saved_case_path" not in relation for relation in lineage)
    else:
        assert result.publication_outcome == recording["publication_outcome"] == "created"
        assert metadata["processing"]["publication"]["status"] == "success"
        assert result.published_case_path == destination
        assert destination.is_file()
        assert any(relation.get("saved_case_path") == destination.name for relation in lineage)


@pytest.mark.asyncio
async def test_create_case_rejects_blank_goal_before_loading_settings(tmp_path: Path) -> None:
    workspace = tmp_path / ".fsq-agent-workspace"
    workspace.mkdir()
    (workspace / ".fsq-agent-workspace").write_text("fsq-agent workspace\n", encoding="utf-8")
    called = False

    def load_settings(_platform: str, _path: Path) -> object:
        nonlocal called
        called = True
        return object()

    with pytest.raises(ApplicationError, match="Goal cannot be empty") as error:
        await create_case(
            CaseCreateRequest(current_directory=tmp_path, platform="web", goal="   "),
            settings_loader=load_settings,
        )

    assert called is False
    assert error.value.code == ApplicationErrorCode.CASE_GOAL_INVALID


@pytest.mark.asyncio
async def test_create_case_requires_workspace_before_settings_or_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def reject_workspace(_request):
        calls.append("workspace")
        raise ApplicationError(
            code=ApplicationErrorCode.WORKSPACE_NOT_INITIALIZED,
            category="workspace_configuration",
            message="not initialized",
        )

    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", reject_workspace)

    with pytest.raises(ApplicationError) as error:
        await create_case(
            CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Verify search"),
            settings_loader=lambda _platform, _path: calls.append("settings"),
            agent_factory=lambda _settings: calls.append("agent"),
        )

    assert error.value.code == ApplicationErrorCode.WORKSPACE_NOT_INITIALIZED
    assert calls == ["workspace"]


@pytest.mark.asyncio
async def test_create_case_settings_failure_does_not_create_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda _request: type("Workspace", (), {"workspace": tmp_path.resolve()})())
    agent_created = False

    def fail_settings(_platform: str, _path: Path):
        raise ApplicationError(code=ApplicationErrorCode.PROVIDER_UNAVAILABLE, category="unavailable", message="provider unavailable")

    def create_agent(_settings):
        nonlocal agent_created
        agent_created = True

    with pytest.raises(ApplicationError) as error:
        await create_case(
            CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Verify search"),
            settings_loader=fail_settings,
            agent_factory=create_agent,
        )

    assert error.value.code == ApplicationErrorCode.PROVIDER_UNAVAILABLE
    assert agent_created is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("recording_status", "has_candidate"), [("recorded", True), ("skipped", False), ("failed", False)])
async def test_create_case_only_returns_recorded_run_local_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recording_status: str, has_candidate: bool) -> None:
    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda _request: type("Workspace", (), {"workspace": tmp_path.resolve()})())
    candidate = tmp_path / "runs" / "run-1" / "candidate.fsq.yaml"
    cases_dir = tmp_path / "cases" / "web"
    settings = _settings(tmp_path)
    settings.cases.dir = cases_dir
    recording = RecordingResult(
        status=recording_status,
        recording_path=tmp_path / "runs" / "run-1" / "recording.json",
        recorded_case_path=candidate,
        published_case_path=None,
        command_count=1,
        required_runtime_secret_names=(),
        warnings=(),
        skipped_tool_calls=(),
        errors=(),
        validation_status="valid",
        draft=False,
    )

    class FakeExecutionService:
        def __init__(self, *, agent) -> None:
            pass

        async def execute(self, request) -> DynamicExecutionResult:
            assert request.record is True
            assert request.publication_directory == cases_dir
            return DynamicExecutionResult(task_result=_task_result(tmp_path), recording=recording)

    monkeypatch.setattr("fsq_agent.application.cases.DynamicExecutionService", FakeExecutionService)
    result = await create_case(
        CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Verify search"),
        settings_loader=lambda _platform, _path: settings,
        agent_factory=lambda _settings: object(),
    )

    assert (result.candidate_case_path == candidate) is has_candidate


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ['{"status":"inconclusive","summary":"6510"}', "6510", '{"status":"inconclusive","summary":"   "}'])
async def test_create_case_preserves_primary_answer_and_authoritative_inconclusive_status(tmp_path, monkeypatch, raw):
    from fsq_agent.models import StepResult

    settings = _settings(tmp_path)
    task_result = _task_result(tmp_path).model_copy(
        update={
            "status": "inconclusive",
            "steps": [StepResult(step_id=1, status="success", tool_name="agent_runtime.runner", actual_outcome=raw)],
            "verification": VerificationResult(status="inconclusive", summary="Coverage remains unproven."),
        }
    )

    async def execute(self, request):
        return SimpleNamespace(task_result=task_result, recording=None)

    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda request: SimpleNamespace(workspace=tmp_path))
    monkeypatch.setattr("fsq_agent.application.cases.DynamicExecutionService.execute", execute)
    result = await create_case(
        CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Return the distance in meters as an integer"),
        settings_loader=lambda path, platform: settings,
        agent_factory=lambda value: object(),
    )
    assert result.summary == ("6510" if raw.startswith('{"status"') and '"6510"' in raw else "Coverage remains unproven.")
    assert result.status == "inconclusive"


@pytest.mark.asyncio
@pytest.mark.parametrize("use_main_answer", [True, False])
async def test_create_case_redacts_provider_auth_and_encoded_runtime_secrets(tmp_path, monkeypatch, use_main_answer):
    from urllib.parse import quote

    from fsq_agent.models import AgentFinalOutput, StepResult

    settings = _settings(tmp_path)
    settings.agent_runtime.api_key = "UNIT_PROVIDER_CREDENTIAL"
    runtime_secret = f"unit private {tmp_path.name}"
    settings.runtime_secrets.set_values({"PRIVATE": runtime_secret})
    encoded = quote(runtime_secret, safe="")
    summary = f"6510\n{settings.agent_runtime.api_key}\nAuthorization: Bearer UNIT_AUTH_CREDENTIAL\nhttps://example.test/?q={encoded}"
    task_result = _task_result(tmp_path).model_copy(
        update={
            "status": "inconclusive",
            "steps": [
                StepResult(
                    step_id=1,
                    status="success",
                    tool_name="agent_runtime.runner",
                    actual_outcome=AgentFinalOutput(status="inconclusive", summary=summary).model_dump_json() if use_main_answer else "not structured output",
                )
            ],
            "verification": VerificationResult(status="inconclusive", summary="Coverage remains unproven." if use_main_answer else summary),
        }
    )

    async def execute(self, request):
        return SimpleNamespace(task_result=task_result, recording=None)

    monkeypatch.setattr("fsq_agent.application.cases.require_initialized_workspace", lambda request: SimpleNamespace(workspace=tmp_path))
    monkeypatch.setattr("fsq_agent.application.cases.DynamicExecutionService.execute", execute)
    result = await create_case(
        CaseCreateRequest(current_directory=tmp_path, platform="web", goal="Return the distance in meters as an integer"),
        settings_loader=lambda path, platform: settings,
        agent_factory=lambda value: object(),
    )
    assert result.summary.startswith("6510\n")
    for private in (settings.agent_runtime.api_key, runtime_secret, encoded, "UNIT_AUTH_CREDENTIAL"):
        assert private not in result.summary
    assert result.status == "inconclusive"
