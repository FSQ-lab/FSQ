# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter
from fsq_agent.agent_engine import (
    ChoiceQuestion,
    DecisionRequest,
    DecisionResult,
    DecisionUsage,
    EngineError,
    NoulQuestion,
    ToolCall,
)
from fsq_agent.agent_engine._systemone_backend import SystemOneDecisionModel
from fsq_agent.drivers.windows._decision_locator import (
    compile_stable_locator,
    extract_candidates,
)
from fsq_agent.harnesses._windows import WindowsHarness
from fsq_agent.models import (
    AgentRuntimeSettings,
    HarnessActionResult,
    HarnessArtifactRef,
    HarnessContext,
    HarnessFunctionSchema,
    WindowsLocator,
)
from fsq_agent.providers._client_config import ProviderClientConfig
from fsq_agent.providers._github_copilot import (
    _DECISION_MODEL_SUPPORT_CACHE,
    SYSTEMONE_DECISION_MODEL_ID,
    _fetch_copilot_models,
    is_github_copilot_decision_model_available,
)
from fsq_agent.providers._session import ModelProviderSession

# ---------------------------------------------------------------------------
# 1. agent_engine: SystemOneDecisionModel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_systemone_decision_model_serializes_request_and_parses_response() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["editor"] = request.headers.get("editor-version")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "microsoft-decision-1.1",
                "answers": {
                    "is_present": {"type": "noul", "noul": 0.992},
                    "el": {
                        "type": "choice",
                        "choice": "1",
                        "confidence": 0.985,
                        "probabilities": {"NONE": 0.005, "0": 0.01, "1": 0.985},
                    },
                },
                "usage": {"input_tokens": 312, "output_tokens": 4},
            },
        )

    model = SystemOneDecisionModel(
        base_url="https://api.enterprise.githubcopilot.com",
        api_key="tok-secret",
        default_headers={"editor-version": "vscode/1.99.0"},
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await model.decide(
            DecisionRequest(
                state="<Window title='App'><Button title='Save' /></Window>",
                questions=(
                    NoulQuestion(name="is_present", instructions="Is Save button present?"),
                    ChoiceQuestion(
                        name="el",
                        instructions="Pick Save button",
                        choices={"NONE": "Absent", "0": "Cancel", "1": "Save"},
                    ),
                ),
            )
        )
    finally:
        await model.aclose()
        await model.aclose()  # idempotent cleanup

    assert captured["url"] == "https://api.enterprise.githubcopilot.com/v1/systemone"
    assert captured["auth"] == "Bearer tok-secret"
    assert captured["editor"] == "vscode/1.99.0"
    assert captured["body"]["model"] == "microsoft-decision-1-1"
    assert captured["body"]["questions"]["is_present"]["type"] == "noul"
    assert captured["body"]["questions"]["el"]["type"] == "choice"
    assert captured["body"]["questions"]["el"]["criteria"] == {"NONE": "Absent", "0": "Cancel", "1": "Save"}

    assert result.noul_answers["is_present"] == pytest.approx(0.992)
    assert result.choice_answers["el"] == "1"
    assert result.choice_confidences["el"] == pytest.approx(0.985)
    assert result.choice_probabilities["el"]["1"] == pytest.approx(0.985)
    assert result.usage == DecisionUsage(input_tokens=312, output_tokens=4, total_tokens=316)


@pytest.mark.asyncio
async def test_systemone_decision_model_validates_inputs_before_transport() -> None:
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    model = SystemOneDecisionModel(
        base_url="https://api.enterprise.githubcopilot.com",
        api_key="tok-secret",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(EngineError) as exc_info:
            await model.decide(DecisionRequest(state="  ", questions=(NoulQuestion(name="q", instructions="check"),)))
        assert exc_info.value.category == "invalid_request"

        with pytest.raises(EngineError) as exc_info:
            await model.decide(
                DecisionRequest(
                    state="ok",
                    questions=(ChoiceQuestion(name="q", instructions="pick", choices={"only": "one"}),),
                )
            )
        assert exc_info.value.category == "invalid_request"
    finally:
        await model.aclose()

    assert called is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_category"),
    [
        (401, "authentication"),
        (429, "rate_limit"),
        (503, "server_error"),
    ],
)
async def test_systemone_decision_model_maps_http_errors_safely(status_code: int, expected_category: str) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="raw secret body should not leak")

    model = SystemOneDecisionModel(
        base_url="https://api.enterprise.githubcopilot.com",
        api_key="tok-secret",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(EngineError) as exc_info:
            await model.decide(
                DecisionRequest(
                    state="snapshot",
                    questions=(NoulQuestion(name="is_present", instructions="present?"),),
                )
            )
        assert exc_info.value.category == expected_category
        assert exc_info.value.status_code == status_code
        assert "tok-secret" not in str(exc_info.value)
        assert "raw secret body" not in str(exc_info.value)
    finally:
        await model.aclose()


@pytest.mark.asyncio
async def test_systemone_decision_model_maps_timeout_and_malformed_response() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    model = SystemOneDecisionModel(
        base_url="https://api.enterprise.githubcopilot.com",
        api_key="tok-secret",
        transport=httpx.MockTransport(timeout_handler),
    )
    try:
        with pytest.raises(EngineError) as exc_info:
            await model.decide(DecisionRequest(state="s", questions=(NoulQuestion(name="q", instructions="i"),)))
        assert exc_info.value.category == "timeout"
    finally:
        await model.aclose()

    bad_model = SystemOneDecisionModel(
        base_url="https://api.enterprise.githubcopilot.com",
        api_key="tok-secret",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"answers": {}})),
    )
    try:
        with pytest.raises(EngineError) as exc_info:
            await bad_model.decide(DecisionRequest(state="s", questions=(NoulQuestion(name="q", instructions="i"),)))
        assert exc_info.value.category == "malformed_response"
    finally:
        await bad_model.aclose()


# ---------------------------------------------------------------------------
# 2. models & providers: AgentRuntimeSettings + Copilot decision detection
# ---------------------------------------------------------------------------


def test_agent_runtime_settings_decision_control_selection_default_and_override() -> None:
    assert AgentRuntimeSettings().decision_control_selection is True
    assert AgentRuntimeSettings(decision_control_selection=False).decision_control_selection is False


def test_copilot_model_discovery_records_decision_model_without_altering_chat_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _DECISION_MODEL_SUPPORT_CACHE.clear()

    class _FakeResponse:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload

    enterprise_payload = {
        "data": [
            {"id": "gpt-5.4", "name": "GPT-5.4", "model_picker_enabled": True, "capabilities": {"type": "chat"}},
            {
                "id": "microsoft-decision-1-1",
                "name": "Microsoft-Decision-1.1",
                "model_picker_enabled": False,
                "capabilities": {"type": "decisions"},
                "supported_endpoints": ["/v1/systemone"],
            },
        ]
    }
    monkeypatch.setattr("fsq_agent.providers._github_copilot.httpx.get", lambda *a, **k: _FakeResponse(enterprise_payload))
    models = _fetch_copilot_models("enterprise", "tok-ent")
    assert [m.id for m, _ in models] == ["gpt-5.4"]
    assert is_github_copilot_decision_model_available("https://api.enterprise.githubcopilot.com", "tok-ent", probe=False) is True

    business_payload = {
        "data": [
            {"id": "gpt-5.4", "name": "GPT-5.4", "model_picker_enabled": True, "capabilities": {"type": "chat"}},
            {
                "id": "gpt-6-luna-decisions",
                "name": "GPT-6 Luna Decisions",
                "model_picker_enabled": False,
                "capabilities": {"type": "decisions"},
                "supported_endpoints": ["/v1/decisions"],
            },
        ]
    }
    monkeypatch.setattr("fsq_agent.providers._github_copilot.httpx.get", lambda *a, **k: _FakeResponse(business_payload))
    biz_models = _fetch_copilot_models("business", "tok-biz")
    assert [m.id for m, _ in biz_models] == ["gpt-5.4"]
    assert is_github_copilot_decision_model_available("https://api.business.githubcopilot.com", "tok-biz", probe=False) is False


@pytest.mark.asyncio
async def test_model_provider_session_get_decision_model_gating_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    probe_calls = 0

    def fail_probe(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal probe_calls
        probe_calls += 1
        raise AssertionError("Should not probe non-Copilot providers or known metadata")

    monkeypatch.setattr("fsq_agent.providers._github_copilot.httpx.get", fail_probe)

    openai_session = ModelProviderSession(ProviderClientConfig(provider="openai", model="gpt-5.4", api_key="sk-test", base_url="https://api.openai.com/v1"))
    assert openai_session.get_decision_model() is None
    assert probe_calls == 0

    copilot_no_decision = ModelProviderSession(
        ProviderClientConfig(
            provider="github_copilot",
            model="gpt-5.4",
            api_key="tok-1",
            base_url="https://api.business.githubcopilot.com",
            metadata={"decision_model": None},
        )
    )
    assert copilot_no_decision.get_decision_model() is None
    assert probe_calls == 0

    copilot_with_decision = ModelProviderSession(
        ProviderClientConfig(
            provider="github_copilot",
            model="gpt-5.4",
            api_key="tok-2",
            base_url="https://api.enterprise.githubcopilot.com",
            metadata={"decision_model": SYSTEMONE_DECISION_MODEL_ID},
        )
    )
    dm = copilot_with_decision.get_decision_model()
    assert dm is not None
    assert dm.model_name == SYSTEMONE_DECISION_MODEL_ID
    assert copilot_with_decision.get_decision_model() is dm
    await copilot_with_decision.close()
    assert probe_calls == 0


# ---------------------------------------------------------------------------
# 3. drivers.windows._decision_locator: pure XML extraction & locator compile
# ---------------------------------------------------------------------------

_SAMPLE_XML = """
<Window title="Microsoft Edge">
  <Pane>
    <Group>
      <Edit title="Address and search bar" automation_id="view_1017" />
      <Button title="Favorites" automation_id="550e8400-e29b-41d4-a716-446655440000" />
      <TabItem title="Settings - Memory usage - 146 MB" />
    </Group>
  </Pane>
  <Window title="Save As">
    <Button title="Close" />
    <Button title="Save" automation_id="1" />
  </Window>
  <Window title="Confirm">
    <Button title="Close" />
    <Button title="OK" />
    <Button title="OK" />
  </Window>
</Window>
""".strip()


def test_extract_candidates_filters_unnamed_containers_and_enforces_limit() -> None:
    result = extract_candidates(_SAMPLE_XML)
    assert result.too_many_candidates is False
    # Unnamed <Pane> and <Group> are filtered out
    tags = [c.control_type for c in result.candidates]
    assert "Pane" not in tags
    assert "Group" not in tags
    assert [c.idx for c in result.candidates] == list(range(len(result.candidates)))
    assert any("in Window 'Save As'" in c.description for c in result.candidates if c.title == "Save")

    limited = extract_candidates(_SAMPLE_XML, max_candidates=3)
    assert limited.too_many_candidates is True
    assert limited.candidates == ()
    assert limited.total_found == len(result.candidates)


def test_compile_stable_locator_priorities_and_uniqueness() -> None:
    extracted = extract_candidates(_SAMPLE_XML)
    by_desc = {c.description: c.idx for c in extracted.candidates}

    # Priority 1: stable automation_id + control_type
    addr_idx = next(idx for desc, idx in by_desc.items() if "Address and search bar" in desc)
    addr_loc = compile_stable_locator(_SAMPLE_XML, addr_idx)
    assert addr_loc == {"control_type": "Edit", "automation_id": "view_1017"}
    WindowsLocator.model_validate(addr_loc)

    # Priority 2: skips transient UUID automation_id and falls back to title + control_type
    fav_idx = next(idx for desc, idx in by_desc.items() if "Favorites" in desc)
    fav_loc = compile_stable_locator(_SAMPLE_XML, fav_idx)
    assert fav_loc == {"control_type": "Button", "title": "Favorites"}
    WindowsLocator.model_validate(fav_loc)

    # Priority 2 volatile suffix -> title_re
    tab_idx = next(idx for desc, idx in by_desc.items() if "Memory usage" in desc)
    tab_loc = compile_stable_locator(_SAMPLE_XML, tab_idx)
    assert tab_loc == {"control_type": "TabItem", "title_re": "^Settings"}
    WindowsLocator.model_validate(tab_loc)

    # Priority 3: parent disambiguation when two 'Close' buttons exist in different dialogs
    save_close_idx = next(idx for desc, idx in by_desc.items() if "title='Close'" in desc and "Save As" in desc)
    save_close_loc = compile_stable_locator(_SAMPLE_XML, save_close_idx)
    assert save_close_loc == {
        "control_type": "Button",
        "title": "Close",
        "parent_control_type": "Window",
        "parent_title": "Save As",
    }
    WindowsLocator.model_validate(save_close_loc)

    # Priority 4: 1-based index disambiguation among identical siblings
    ok_indices = [c.idx for c in extracted.candidates if c.title == "OK"]
    assert len(ok_indices) == 2
    second_ok_loc = compile_stable_locator(_SAMPLE_XML, ok_indices[1])
    assert second_ok_loc == {
        "control_type": "Button",
        "title": "OK",
        "parent_control_type": "Window",
        "parent_title": "Confirm",
        "index": 2,
    }
    WindowsLocator.model_validate(second_ok_loc)

    # Out-of-range idx returns None
    assert compile_stable_locator(_SAMPLE_XML, 999) is None


# ---------------------------------------------------------------------------
# 4. adapters.coding_agent: HarnessToolAdapter control_description bridge
# ---------------------------------------------------------------------------


class _FakeDecisionModel:
    def __init__(self, responses: list[DecisionResult | Exception]) -> None:
        self._responses = list(responses)
        self.requests: list[DecisionRequest] = []

    @property
    def model_name(self) -> str:
        return SYSTEMONE_DECISION_MODEL_ID

    async def decide(self, request: DecisionRequest) -> DecisionResult:
        self.requests.append(request)
        outcome = self._responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        return None


class _FakeWindowsHarness:
    def __init__(self, xml: str | None = _SAMPLE_XML) -> None:
        self.xml = xml
        self.invoked_steps: list[Any] = []

    def action_space(self) -> list[HarnessFunctionSchema]:
        locator_schema = {
            "type": "object",
            "properties": {
                "title": {"type": ["string", "null"]},
                "title_re": {"type": ["string", "null"]},
                "control_type": {"type": ["string", "null"]},
                "automation_id": {"type": ["string", "null"]},
                "index": {"type": ["integer", "null"]},
                "parent_title": {"type": ["string", "null"]},
                "parent_control_type": {"type": ["string", "null"]},
                "parent_automation_id": {"type": ["string", "null"]},
            },
            "additionalProperties": False,
        }
        point_schema = {
            "type": ["object", "null"],
            "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
            "additionalProperties": False,
        }
        return [
            HarnessFunctionSchema(
                name="click_on",
                description="Click a Windows control.",
                platform="windows",
                driver_method="click_on",
                fsq_action_name="clickOn",
                metadata={"capability_name": "click_on", "step_kind": "action", "executor_kind": "driver"},
                params_json_schema={
                    "type": "object",
                    "properties": {"locator": {"anyOf": [locator_schema, {"type": "null"}]}, "point": point_schema},
                    "additionalProperties": False,
                },
            ),
            HarnessFunctionSchema(
                name="type_text",
                description="Type into a Windows control.",
                platform="windows",
                driver_method="type_text",
                fsq_action_name="typeText",
                metadata={"capability_name": "type_text", "step_kind": "action", "executor_kind": "driver"},
                params_json_schema={
                    "type": "object",
                    "properties": {"locator": locator_schema, "text": {"type": "string"}},
                    "required": ["locator", "text"],
                    "additionalProperties": False,
                },
            ),
            HarnessFunctionSchema(
                name="assert_visible",
                description="Assert a Windows control is visible.",
                platform="windows",
                driver_method="assert_visible",
                fsq_action_name="assertVisible",
                metadata={"capability_name": "assert_visible", "step_kind": "assertion", "executor_kind": "driver"},
                params_json_schema={
                    "type": "object",
                    "properties": {"locator": locator_schema},
                    "required": ["locator"],
                    "additionalProperties": False,
                },
            ),
        ]

    def get_context(self) -> HarnessContext:
        return HarnessContext(platform="windows")

    def before_action(self, step: Any, context: HarnessContext) -> None:
        return None

    def after_action(self, step: Any, context: HarnessContext, result: HarnessActionResult) -> None:
        return None

    def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
        self.invoked_steps.append(step)
        return HarnessActionResult(status="passed", action_name=step.action_name, output={"clicked": True})

    def capture_artifact(self, kind: str, reason: str, step_id: str, phase: str, context: HarnessContext) -> HarnessArtifactRef:
        return HarnessArtifactRef(
            artifact_id=f"{step_id}-{phase}-{kind}",
            kind=kind,
            path=f"artifacts/{step_id}-{phase}.png",
            mime_type="image/png",
            size_bytes=8,
            sha256="0" * 64,
        )

    def classify_error(self, error: BaseException, phase: Any, step: Any) -> str:
        return "harness_error"

    def capture_decision_snapshot(self) -> str | None:
        return self.xml

    def extract_decision_candidates(self, xml: str, *, max_candidates: int = 200) -> Any:
        return extract_candidates(xml, max_candidates=max_candidates)

    def compile_decision_locator(self, xml: str, idx: int) -> dict[str, Any] | None:
        return compile_stable_locator(xml, idx)


def test_harness_tool_adapter_schema_injection_gating() -> None:
    harness = _FakeWindowsHarness()
    dm = _FakeDecisionModel([])

    # Active on Windows with decision_model + enabled
    adapter = HarnessToolAdapter(harness, run_id="run-1", platform="windows", decision_model=dm, decision_control_selection_enabled=True)
    assert adapter.decision_control_selection_active() is True
    tools = {t.name: t for t in adapter.build_tools()}
    assert "control_description" in tools["click_on"].parameters_schema["properties"]
    assert "control_description" in tools["type_text"].parameters_schema["properties"]
    # type_text locator becomes nullable so strict schema accepts control_description without locator
    assert "null" in tools["type_text"].parameters_schema["properties"]["locator"]["type"]
    # Assertion tools do NOT receive control_description
    assert "control_description" not in tools["assert_visible"].parameters_schema["properties"]

    # Disabled via setting
    disabled = HarnessToolAdapter(harness, run_id="run-1", platform="windows", decision_model=dm, decision_control_selection_enabled=False)
    assert disabled.decision_control_selection_active() is False
    disabled_tools = {t.name: t for t in disabled.build_tools()}
    assert "control_description" not in disabled_tools["click_on"].parameters_schema["properties"]

    # No decision model
    no_dm = HarnessToolAdapter(harness, run_id="run-1", platform="windows", decision_model=None)
    assert no_dm.decision_control_selection_active() is False


@pytest.mark.asyncio
async def test_harness_tool_adapter_dual_gate_pass_dispatches_compiled_locator() -> None:
    harness = _FakeWindowsHarness()
    extracted = extract_candidates(_SAMPLE_XML)
    save_idx = next(c.idx for c in extracted.candidates if c.title == "Save")

    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={"is_present": 0.99},
                choice_answers={"el": str(save_idx)},
                choice_confidences={"el": 0.995},
                choice_probabilities={"el": {"NONE": 0.001, str(save_idx): 0.995}},
                usage=DecisionUsage(input_tokens=420, output_tokens=5, total_tokens=425),
                model=SYSTEMONE_DECISION_MODEL_ID,
            )
        ]
    )
    metrics_seen: list[dict[str, Any]] = []
    adapter = HarnessToolAdapter(
        harness,
        run_id="run-1",
        platform="windows",
        decision_model=dm,
        on_decision_event=metrics_seen.append,
    )
    click_tool = next(t for t in adapter.build_tools() if t.name == "click_on")

    raw_out = await click_tool.invoke(ToolCall(name="click_on", arguments={"control_description": "Save button in Save As dialog"}, call_id="c1"))
    out = json.loads(raw_out)
    assert out["status"] == "passed"
    assert len(harness.invoked_steps) == 1
    dispatched = harness.invoked_steps[0]
    assert "control_description" not in dispatched.params
    assert dispatched.params["locator"] == {"control_type": "Button", "automation_id": "1"}
    assert len(metrics_seen) == 1
    assert metrics_seen[0]["resolved"] is True
    assert metrics_seen[0]["input_tokens"] == 420


@pytest.mark.asyncio
async def test_harness_tool_adapter_mutual_exclusivity_and_unresolved_paths_never_call_step_runner() -> None:
    harness = _FakeWindowsHarness()
    extracted = extract_candidates(_SAMPLE_XML)
    idx0, idx1 = str(extracted.candidates[0].idx), str(extracted.candidates[1].idx)

    dm = _FakeDecisionModel(
        [
            # 1. NONE -> not_present
            DecisionResult(
                noul_answers={"is_present": 0.02},
                choice_answers={"el": "NONE"},
                choice_confidences={"el": 0.99},
                choice_probabilities={"el": {"NONE": 0.99, idx0: 0.008, idx1: 0.002}},
            ),
            # 2. Low confidence -> low_confidence
            DecisionResult(
                noul_answers={"is_present": 0.70},
                choice_answers={"el": idx0},
                choice_confidences={"el": 0.80},
                choice_probabilities={"el": {idx0: 0.80, idx1: 0.05}},
            ),
            # 3. Ambiguous (Top-2 margin < 0.15) -> ambiguous
            DecisionResult(
                noul_answers={"is_present": 0.80},
                choice_answers={"el": idx0},
                choice_confidences={"el": 0.52},
                choice_probabilities={"el": {idx0: 0.52, idx1: 0.45}},
            ),
            # 4. Decision service error -> decision_unavailable
            EngineError("timeout", "Decision model request timed out."),
        ]
    )
    adapter = HarnessToolAdapter(harness, run_id="run-1", platform="windows", decision_model=dm)
    click_tool = next(t for t in adapter.build_tools() if t.name == "click_on")

    # Mutual exclusivity rejected before DecisionModel or StepRunner
    conflict = json.loads(
        await click_tool.invoke(
            ToolCall(
                name="click_on",
                arguments={"locator": {"title": "Save"}, "control_description": "Save button"},
                call_id="c-conflict",
            )
        )
    )
    assert conflict["status"] == "failed"
    assert len(dm.requests) == 0

    # 1. not_present
    r1 = json.loads(await click_tool.invoke(ToolCall(name="click_on", arguments={"control_description": "Delete everything"}, call_id="c1")))
    assert r1["status"] == "not_resolved"
    assert r1["reason"] == "not_present"
    assert "<Window" not in json.dumps(r1)

    # 2. low_confidence
    r2 = json.loads(await click_tool.invoke(ToolCall(name="click_on", arguments={"control_description": "Some button"}, call_id="c2")))
    assert r2["status"] == "not_resolved"
    assert r2["reason"] == "low_confidence"
    assert len(r2["top_candidates"]) <= 3

    # 3. ambiguous
    r3 = json.loads(await click_tool.invoke(ToolCall(name="click_on", arguments={"control_description": "Close button"}, call_id="c3")))
    assert r3["status"] == "not_resolved"
    assert r3["reason"] == "ambiguous"

    # 4. decision_unavailable
    r4 = json.loads(await click_tool.invoke(ToolCall(name="click_on", arguments={"control_description": "Save button"}, call_id="c4")))
    assert r4["status"] == "not_resolved"
    assert r4["reason"] == "decision_unavailable"

    # 5. snapshot_unavailable
    harness.xml = None
    r5 = json.loads(await click_tool.invoke(ToolCall(name="click_on", arguments={"control_description": "Save button"}, call_id="c5")))
    assert r5["status"] == "not_resolved"
    assert r5["reason"] == "snapshot_unavailable"

    assert len(harness.invoked_steps) == 0


def test_windows_harness_decision_helpers_delegate_cleanly() -> None:
    class _FakeDriver:
        def ui_snapshot(self, _params: Any) -> dict[str, object]:
            return {"format": "xml", "xml": _SAMPLE_XML}

    harness = WindowsHarness(driver=_FakeDriver())  # type: ignore[arg-type]
    xml = harness.capture_decision_snapshot()
    assert xml == _SAMPLE_XML
    extracted = harness.extract_decision_candidates(xml)
    assert extracted.too_many_candidates is False
    save_idx = next(c.idx for c in extracted.candidates if c.title == "Save")
    assert harness.compile_decision_locator(xml, save_idx) == {"control_type": "Button", "automation_id": "1"}


def test_compile_stable_locator_excludes_root_and_avoids_root_or_ambiguous_parent_constraints() -> None:
    xml = """
    <Window title="Root App">
      <Pane>
        <Button title="Duplicate" />
        <Button title="Duplicate" />
      </Pane>
      <Group title="RepeatedGroup">
        <Button title="Item" />
      </Group>
      <Group title="RepeatedGroup">
        <Button title="Item" />
      </Group>
    </Window>
    """.strip()
    extracted = extract_candidates(xml)
    # Root <Window title="Root App"> must NOT be included as a candidate
    assert all(c.title != "Root App" for c in extracted.candidates)

    # Siblings directly under unnamed <Pane> under root must NOT emit parent_title="Root App"
    dup_indices = [c.idx for c in extracted.candidates if c.title == "Duplicate"]
    assert len(dup_indices) == 2
    second_dup = compile_stable_locator(xml, dup_indices[1])
    assert second_dup == {"control_type": "Button", "title": "Duplicate", "index": 2}
    assert "parent_title" not in second_dup

    # Items under duplicate-named non-root parents must NOT emit ambiguous parent_title="RepeatedGroup"
    item_indices = [c.idx for c in extracted.candidates if c.title == "Item"]
    assert len(item_indices) == 2
    second_item = compile_stable_locator(xml, item_indices[1])
    assert second_item == {"control_type": "Button", "title": "Item", "index": 2}
    assert "parent_title" not in second_item


@pytest.mark.asyncio
async def test_model_provider_session_close_closes_decision_model_even_when_provider_close_raises() -> None:
    decision_closed = False

    class _FailingProvider:
        def get_model(self, model_name: str) -> Any:
            return None

        async def aclose(self) -> None:
            raise RuntimeError("provider close boom")

    class _TrackingDecisionModel:
        @property
        def model_name(self) -> str:
            return SYSTEMONE_DECISION_MODEL_ID

        async def decide(self, request: DecisionRequest) -> DecisionResult:
            raise NotImplementedError

        async def aclose(self) -> None:
            nonlocal decision_closed
            decision_closed = True

    session = ModelProviderSession(
        ProviderClientConfig(
            provider="github_copilot",
            model="gpt-5.4",
            api_key="tok-2",
            base_url="https://api.enterprise.githubcopilot.com",
            metadata={"decision_model": SYSTEMONE_DECISION_MODEL_ID},
        ),
        provider_factory=lambda **_: _FailingProvider(),
    )
    session._model_provider = _FailingProvider()  # type: ignore[assignment]
    session._decision_model = _TrackingDecisionModel()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="provider close boom"):
        await session.close()
    assert decision_closed is True
    assert session._decision_model is None
