# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import yaml

from fsq_agent.adapters.coding_agent._decision_subgoal import (
    DECISION_SUBGOAL_TOOL_NAME,
    build_decision_subgoal_tool,
    supports_decision_subgoal,
)
from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter
from fsq_agent.adapters.coding_agent._subgoal_evidence import (
    extract_sibling_position,
    extract_window_context,
    project_subgoal_completion,
)
from fsq_agent.agent_engine import (
    ChoiceQuestion,
    DecisionRequest,
    DecisionResult,
    DecisionUsage,
    EngineError,
    NoulQuestion,
    ToolCall,
)
from fsq_agent.agent_engine._runner import _invoke_tool
from fsq_agent.agent_engine._systemone_backend import SystemOneDecisionModel
from fsq_agent.drivers._capabilities import WINDOWS_DRIVER_ACTION_CATALOG
from fsq_agent.drivers.windows._decision_locator import (
    _build_parent_map,
    _count_matches,
    _parse_xml,
    compile_stable_locator,
    extract_candidates,
    format_compact_decision_state,
    snapshot_fingerprint,
)
from fsq_agent.harnesses._windows import WindowsHarness
from fsq_agent.models import (
    AgentRuntimeSettings,
    ExecutableStep,
    HarnessActionResult,
    HarnessArtifactRef,
    HarnessContext,
    HarnessFunctionSchema,
    WindowsClickOnParams,
    WindowsLocator,
    WindowsUiSnapshotParams,
)
from fsq_agent.providers._client_config import ProviderClientConfig
from fsq_agent.providers._github_copilot import (
    _DECISION_MODEL_SUPPORT_CACHE,
    SYSTEMONE_DECISION_MODEL_ID,
    _fetch_copilot_models,
    is_github_copilot_decision_model_available,
)
from fsq_agent.providers._session import ModelProviderSession

if TYPE_CHECKING:
    from pathlib import Path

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

    limited_strict = extract_candidates(_SAMPLE_XML, max_candidates=3, prune_overflow=False)
    assert limited_strict.too_many_candidates is True
    assert limited_strict.candidates == ()
    assert limited_strict.total_found == len(result.candidates)

    # Default prune_overflow=True deterministically retains highest-priority controls and preserves original XML idx.
    big_xml = (
        '<Window title="Settings">'
        + "".join(f'<Text title="Label {i}" />' for i in range(10))
        + '<Edit title="Search settings" automation_id="searchBox" />'
        + '<Button title="Profiles" automation_id="profilesBtn" />'
        + "</Window>"
    )
    pruned = extract_candidates(big_xml, max_candidates=3)
    assert pruned.too_many_candidates is False
    assert pruned.pruned is True
    assert len(pruned.candidates) == 3
    retained_types = [c.control_type for c in pruned.candidates]
    assert "Edit" in retained_types
    assert "Button" in retained_types
    # Preserved idx still compiles cleanly against the full XML tree.
    btn = next(c for c in pruned.candidates if c.title == "Profiles")
    assert compile_stable_locator(big_xml, btn.idx) == {"control_type": "Button", "automation_id": "profilesBtn"}

    # Hard ceiling (> 2 * max_candidates high-priority interactive controls) still reports too_many_candidates.
    huge_interactive_xml = '<Window title="Dense">' + "".join(f'<Button title="Btn {i}" automation_id="b{i}" />' for i in range(9)) + "</Window>"
    overflow = extract_candidates(huge_interactive_xml, max_candidates=3)
    assert overflow.too_many_candidates is True
    assert overflow.candidates == ()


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


def test_compile_stable_locator_omits_volatile_omnibox_title() -> None:
    xml = '<Window title="Edge"><Edit title="apple" automation_id="view_1017" /></Window>'
    assert compile_stable_locator(xml, 0) == {"control_type": "Edit", "automation_id": "view_1017"}


def test_compile_stable_locator_keeps_title_to_disambiguate_editable_automation_id() -> None:
    xml = '<Window title="Edge"><Edit title="apple" automation_id="view_1017" /><Edit title="pear" automation_id="view_1017" /><Edit title="apple" automation_id="other" /></Window>'
    assert compile_stable_locator(xml, 0) == {"control_type": "Edit", "automation_id": "view_1017", "title": "apple"}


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
    def __init__(self, xml_sequence: list[str | None] | None = None, *, cached_xml: str | None = None, fail_action: str | None = None) -> None:
        self._xml_sequence = list(xml_sequence) if xml_sequence is not None else [_SAMPLE_XML]
        self._cached_xml = cached_xml
        self.capture_calls = 0
        self.invoked_steps: list[Any] = []
        self.fail_action = fail_action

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
                    "properties": {"target": {"type": "string"}, "locator": {"anyOf": [locator_schema, {"type": "null"}]}, "point": point_schema},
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
                    "properties": {"target": {"type": "string"}, "locator": locator_schema, "text": {"type": "string"}, "clear": {"type": "boolean"}},
                    "required": ["locator", "text"],
                    "additionalProperties": False,
                },
            ),
            HarnessFunctionSchema(
                name="press_key",
                description="Press a Windows key.",
                platform="windows",
                driver_method="press_key",
                fsq_action_name="pressKey",
                metadata={"capability_name": "press_key", "step_kind": "action", "executor_kind": "driver"},
                params_json_schema={
                    "type": "object",
                    "properties": {"key": {"type": "string"}, "scope": {"type": ["string", "null"], "enum": ["window", "desktop", None]}},
                    "required": ["key"],
                    "additionalProperties": False,
                },
            ),
            HarnessFunctionSchema(
                name="scroll_on",
                description="Scroll a Windows control.",
                platform="windows",
                driver_method="scroll_on",
                fsq_action_name="scrollOn",
                metadata={"capability_name": "scroll_on", "step_kind": "action", "executor_kind": "driver"},
                params_json_schema={
                    "type": "object",
                    "properties": {"target": {"type": "string"}, "locator": locator_schema, "wheel_dist": {"type": "integer"}},
                    "required": ["locator", "wheel_dist"],
                    "additionalProperties": False,
                },
            ),
            HarnessFunctionSchema(
                name="wait_ms",
                description="Wait milliseconds.",
                platform="windows",
                driver_method="wait_ms",
                fsq_action_name="waitMs",
                metadata={"capability_name": "wait_ms", "step_kind": "action", "executor_kind": "common"},
                params_json_schema={
                    "type": "object",
                    "properties": {"duration_ms": {"type": "integer"}, "reason": {"type": ["string", "null"]}},
                    "required": ["duration_ms"],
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
            *(
                HarnessFunctionSchema(
                    name=definition.canonical_name,
                    description=definition.action_name,
                    platform="windows",
                    driver_method=definition.method_name,
                    fsq_action_name=definition.action_name,
                    metadata={"capability_name": definition.canonical_name, "step_kind": definition.step_kind, "executor_kind": "driver"},
                    params_json_schema=definition.params_model.model_json_schema(),
                )
                for alias, definition in WINDOWS_DRIVER_ACTION_CATALOG.items()
                if alias in {"launchApp", "killApp", "rightClickOn", "hoverOn", "assertState", "assertNotVisible"} and definition.params_model is not None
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
        self._cached_xml = None
        if step.action_name == self.fail_action:
            return HarnessActionResult(status="failed", action_name=step.action_name, error_message="Test dispatch failure")
        return HarnessActionResult(status="passed", action_name=step.action_name, output={"ok": True})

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

    def peek_cached_decision_snapshot(self) -> str | None:
        return self._cached_xml

    def capture_decision_snapshot(self) -> str | None:
        self.capture_calls += 1
        if len(self._xml_sequence) > 1:
            xml = self._xml_sequence.pop(0)
        else:
            xml = self._xml_sequence[0] if self._xml_sequence else None
        self._cached_xml = xml
        return xml

    def extract_decision_candidates(self, xml: str, *, max_candidates: int = 200) -> Any:
        return extract_candidates(xml, max_candidates=max_candidates)

    def compile_decision_locator(self, xml: str, idx: int) -> dict[str, Any] | None:
        return compile_stable_locator(xml, idx)


def test_option_2b_removes_control_description_and_gates_run_ui_subgoal() -> None:
    harness = _FakeWindowsHarness()
    dm = _FakeDecisionModel([])

    adapter = HarnessToolAdapter(harness, run_id="run-1", platform="windows")
    tools = {t.name: t for t in adapter.build_tools()}
    assert "control_description" not in tools["click_on"].parameters_schema["properties"]
    assert "control_description" not in tools["type_text"].parameters_schema["properties"]
    assert "control_description" not in tools["assert_visible"].parameters_schema["properties"]

    assert supports_decision_subgoal(harness, platform="windows", enabled=True, decision_model=dm) is True
    assert supports_decision_subgoal(harness, platform="windows", enabled=False, decision_model=dm) is False
    assert supports_decision_subgoal(harness, platform="windows", enabled=True, decision_model=None) is False
    assert supports_decision_subgoal(harness, platform="web", enabled=True, decision_model=dm) is False


def test_compact_decision_state_and_snapshot_fingerprint() -> None:
    ext1 = extract_candidates(_SAMPLE_XML)
    ext2 = extract_candidates(_SAMPLE_XML.replace('title="Save"', 'title="Saved"'))
    assert snapshot_fingerprint(ext1.candidates) != snapshot_fingerprint(ext2.candidates)

    edit_cand = next(c for c in ext1.candidates if c.control_type == "Edit")
    assert edit_cand.editable is True
    assert edit_cand.clickable is True

    compact = format_compact_decision_state(
        subgoal="Type URL and click Save",
        candidates=ext1.candidates,
        recent_actions=[{"step": 1, "action": "click"}],
        text_inputs=["edge://settings"],
        keys=["{ENTER}"],
    )
    assert "<Window" not in compact
    parsed = json.loads(compact)
    assert parsed["goal"] == "Type URL and click Save"
    assert parsed["text_inputs"] == {"0": "edge://settings"}
    assert len(parsed["elements"]) == len(ext1.candidates)

    # Unnamed / duplicate controls include parent and class_name context (e.g. Edge OmniboxViewViews)
    edge_xml = """
    <Window title="New tab - Microsoft Edge">
      <ToolBar title="App bar">
        <Edit class_name="OmniboxViewViews" automation_id="view_1017" />
      </ToolBar>
      <Document title="New Tab">
        <Edit class_name="SearchBox" />
      </Document>
      <Button title="Refresh" class_name="ToolbarButton" />
    </Window>
    """.strip()
    edge_ext = extract_candidates(edge_xml)
    edge_state = json.loads(format_compact_decision_state(subgoal="Type 'cat' in address bar", candidates=edge_ext.candidates, recent_actions=[]))
    by_idx = {el["idx"]: el for el in edge_state["elements"]}
    omnibox = next(c for c in edge_ext.candidates if c.class_name == "OmniboxViewViews")
    refresh = next(c for c in edge_ext.candidates if c.title == "Refresh")
    assert by_idx[omnibox.idx]["class"] == "OmniboxViewViews"
    assert by_idx[omnibox.idx]["parent"] == "ToolBar 'App bar'"
    assert "OmniboxViewViews" in omnibox.description
    assert "ToolBar 'App bar'" in omnibox.description
    # Uniquely titled Refresh stays compact without class/parent bloat
    assert "class" not in by_idx[refresh.idx]
    assert "parent" not in by_idx[refresh.idx]


@pytest.mark.asyncio
async def test_run_ui_subgoal_ordered_steps_queue_reuses_cache_and_zero_rtt_for_press_key_and_wait() -> None:
    xml_step1 = _SAMPLE_XML
    xml_step3 = '<Window title="Settings - Microsoft Edge"><Document title="Settings"><Button title="Profiles" automation_id="profilesBtn" /></Document></Window>'
    xml_step4 = '<Window title="Settings - Microsoft Edge"><Document title="Settings"><Button title="Profiles" automation_id="profilesBtn" selected="true" /></Document></Window>'

    ext1 = extract_candidates(xml_step1)
    edit_idx = str(next(c.idx for c in ext1.candidates if c.control_type == "Edit"))
    ext3 = extract_candidates(xml_step3)
    profiles_idx = str(next(c.idx for c in ext3.candidates if c.title == "Profiles"))

    # Lazy snapshots: step 0 reuses cached xml_step1; press_key & wait skip redundant snapshots; step 3 captures xml_step3; default capture_final_snapshot=False skips terminal snapshot!
    harness = _FakeWindowsHarness(xml_sequence=[xml_step3, xml_step4], cached_xml=xml_step1)
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "type_text_target": edit_idx},
                choice_confidences={"step_action": 0.96, "type_text_target": 0.99},
                choice_probabilities={},
                usage=DecisionUsage(input_tokens=410, output_tokens=2, total_tokens=412),
                model=SYSTEMONE_DECISION_MODEL_ID,
            ),
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": profiles_idx},
                choice_confidences={"step_action": 0.98, "click_target": 0.99},
                choice_probabilities={},
                usage=DecisionUsage(input_tokens=310, output_tokens=2, total_tokens=312),
                model=SYSTEMONE_DECISION_MODEL_ID,
            ),
        ]
    )
    metrics_seen: list[dict[str, Any]] = []
    adapter = HarnessToolAdapter(harness, run_id="run-1", platform="windows")
    subgoal_tool = build_decision_subgoal_tool(
        harness_adapter=adapter,
        decision_model=dm,
        on_decision_event=metrics_seen.append,
    )
    assert subgoal_tool.name == DECISION_SUBGOAL_TOOL_NAME

    raw = await subgoal_tool.invoke(
        ToolCall(
            name=DECISION_SUBGOAL_TOOL_NAME,
            arguments={
                "steps": [
                    {"action": "type_text", "goal": "Type edge://settings in address bar", "text": "edge://settings"},
                    {"action": "press_key", "key": "{ENTER}"},
                    {"action": "wait", "duration_ms": 200},
                    {"action": "click", "goal": "Click Profiles button"},
                ]
            },
            call_id="sg-1",
        )
    )
    out = json.loads(raw)
    assert out["status"] == "done"
    assert out["reason"] == "subgoal_completed"
    assert out["failed_step_index"] is None
    assert [s["action_name"] for s in out["steps_executed"]] == ["type_text", "press_key", "wait_ms", "click_on"]
    assert out["ui_snapshot"] is None
    assert harness.capture_calls == 1
    assert all("<Window" not in req.state for req in dm.requests)
    assert [s.action_name for s in harness.invoked_steps] == ["type_text", "press_key", "wait_ms", "click_on"]
    assert harness.invoked_steps[0].params["text"] == "edge://settings"
    assert harness.invoked_steps[1].params["key"] == "{ENTER}"
    assert harness.invoked_steps[2].params == {"duration_ms": 200}
    # Only 2 Decision calls for 4 steps (press_key & wait take 0 Decision RTTs)!
    assert out["metrics"]["decision_calls"] == 2
    assert out["metrics"]["decision_input_tokens"] == 410 + 310
    assert len(metrics_seen) == 2


@pytest.mark.asyncio
async def test_run_ui_subgoal_guardrails_low_confidence_stall_and_unavailable() -> None:
    ext = extract_candidates(_SAMPLE_XML)
    save_idx = str(next(c.idx for c in ext.candidates if c.title == "Save"))

    # Low step_action confidence
    harness1 = _FakeWindowsHarness(xml_sequence=[_SAMPLE_XML])
    dm1 = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": save_idx},
                choice_confidences={"step_action": 0.25, "click_target": 0.99},
                choice_probabilities={},
            )
        ]
    )
    tool1 = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness1, run_id="r1", platform="windows"), decision_model=dm1)
    r1 = json.loads(await tool1.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Click Save"}]}, call_id="c1")))
    assert r1["status"] == "blocked"
    assert r1["reason"] == "low_confidence"
    assert r1["failed_step_index"] == 0
    assert r1["ui_snapshot"] == _SAMPLE_XML
    assert len(harness1.invoked_steps) == 0

    # Low click_target confidence
    harness2 = _FakeWindowsHarness(xml_sequence=[_SAMPLE_XML])
    dm2 = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": save_idx},
                choice_confidences={"step_action": 0.92, "click_target": 0.60},
                choice_probabilities={},
            )
        ]
    )
    tool2 = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness2, run_id="r2", platform="windows"), decision_model=dm2)
    r2 = json.loads(await tool2.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Click Save"}]}, call_id="c2")))
    assert r2["status"] == "blocked"
    assert r2["reason"] == "low_confidence"
    assert r2["failed_step_index"] == 0
    assert len(harness2.invoked_steps) == 0

    # Stalled on unchanged fingerprint after 2 SCROLL_DOWN retries within one step
    scrollable_xml = '<Window title="Settings - Microsoft Edge"><Document title="Settings" automation_id="docRoot"><Button title="Save" automation_id="saveBtn" /></Document></Window>'
    harness3 = _FakeWindowsHarness(xml_sequence=[scrollable_xml, scrollable_xml, scrollable_xml])
    dm3 = _FakeDecisionModel(
        [
            DecisionResult(noul_answers={}, choice_answers={"step_action": "SCROLL_DOWN"}, choice_confidences={"step_action": 0.95}, choice_probabilities={}),
            DecisionResult(noul_answers={}, choice_answers={"step_action": "SCROLL_DOWN"}, choice_confidences={"step_action": 0.95}, choice_probabilities={}),
        ]
    )
    tool3 = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness3, run_id="r3", platform="windows"), decision_model=dm3)
    r3 = json.loads(await tool3.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Click hidden button"}]}, call_id="c3")))
    assert r3["status"] == "stalled"
    assert r3["reason"] == "unchanged_fingerprint"
    assert r3["failed_step_index"] == 0
    assert [s["action_name"] for s in r3["steps_executed"]] == ["scroll_on", "scroll_on"]

    # Decision unavailable -> graceful fallback
    harness4 = _FakeWindowsHarness(xml_sequence=[_SAMPLE_XML])
    dm4 = _FakeDecisionModel([EngineError("timeout", "Decision timed out.")])
    tool4 = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness4, run_id="r4", platform="windows"), decision_model=dm4)
    r4 = json.loads(await tool4.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Click Save"}]}, call_id="c4")))
    assert r4["status"] == "unavailable"
    assert r4["reason"] == "decision_unavailable"
    assert r4["failed_step_index"] == 0
    assert r4["ui_snapshot"] == _SAMPLE_XML


@pytest.mark.asyncio
async def test_run_ui_subgoal_wait_scroll_retry_blocked_cancel_validation_and_snapshot_retry() -> None:
    scrollable_xml = '<Window title="Settings - Microsoft Edge"><Document title="Settings" automation_id="docRoot"><Button title="Save" automation_id="saveBtn" /></Document></Window>'
    xml_after_scroll = '<Window title="Settings - Microsoft Edge"><Document title="Settings" automation_id="docRoot"><Button title="Save" automation_id="saveBtn" /><Button title="Reset" automation_id="resetBtn" /></Document></Window>'
    ext_after = extract_candidates(xml_after_scroll)
    reset_idx = str(next(c.idx for c in ext_after.candidates if c.title == "Reset"))

    # WAIT then SCROLL_DOWN reveals target -> EXECUTE succeeds within 2 per-step retries!
    harness = _FakeWindowsHarness(xml_sequence=[scrollable_xml, scrollable_xml, xml_after_scroll, xml_after_scroll])
    dm = _FakeDecisionModel(
        [
            DecisionResult(noul_answers={}, choice_answers={"step_action": "WAIT"}, choice_confidences={"step_action": 0.91}, choice_probabilities={}),
            DecisionResult(noul_answers={}, choice_answers={"step_action": "SCROLL_DOWN"}, choice_confidences={"step_action": 0.93}, choice_probabilities={}),
            DecisionResult(
                noul_answers={}, choice_answers={"step_action": "EXECUTE", "click_target": reset_idx}, choice_confidences={"step_action": 0.96, "click_target": 0.98}, choice_probabilities={}
            ),
        ]
    )
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-wait", platform="windows"), decision_model=dm)
    res = json.loads(await tool.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Click Reset"}]}, call_id="c-wait")))
    assert res["status"] == "done"
    assert [s.action_name for s in harness.invoked_steps] == ["wait_ms", "scroll_on", "click_on"]
    assert harness.invoked_steps[0].params == {"duration_ms": 500}
    assert harness.invoked_steps[1].params["wheel_dist"] == -5
    # Only 1 clickable candidate in initial snapshot -> click_target head omitted from fan-out.
    assert "click_target" not in dm.requests[0].questions

    # BLOCKED by model
    harness_blk = _FakeWindowsHarness(xml_sequence=[scrollable_xml])
    dm_blk = _FakeDecisionModel([DecisionResult(noul_answers={}, choice_answers={"step_action": "BLOCKED"}, choice_confidences={"step_action": 0.94}, choice_probabilities={})])
    tool_blk = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness_blk, run_id="r-blk", platform="windows"), decision_model=dm_blk)
    res_blk = json.loads(await tool_blk.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Open missing dialog"}]}, call_id="c-blk")))
    assert res_blk["status"] == "blocked"
    assert res_blk["reason"] == "model_blocked"
    assert res_blk["failed_step_index"] == 0

    # Transient snapshot failure recovers on 300ms retry when capture_final_snapshot=True!
    harness_retry = _FakeWindowsHarness(xml_sequence=[None, _SAMPLE_XML])
    tool_retry = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness_retry, run_id="r-retry", platform="windows"), decision_model=_FakeDecisionModel([]))
    res_retry = json.loads(
        await tool_retry.invoke(
            ToolCall(
                name=DECISION_SUBGOAL_TOOL_NAME,
                arguments={"steps": [{"action": "press_key", "key": "{ENTER}"}], "capture_final_snapshot": True},
                call_id="c-retry",
            )
        )
    )
    assert res_retry["status"] == "done"
    assert res_retry["ui_snapshot"] == _SAMPLE_XML
    assert harness_retry.capture_calls == 2

    # Wall-clock budget exceeded exits cleanly with blocked / time_budget_exceeded and latest ui_snapshot
    harness_to = _FakeWindowsHarness(xml_sequence=[_SAMPLE_XML])
    tool_to = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness_to, run_id="r-to", platform="windows"),
        decision_model=_FakeDecisionModel([]),
        wall_clock_budget_seconds=0.0,
    )
    res_to = json.loads(
        await tool_to.invoke(
            ToolCall(
                name=DECISION_SUBGOAL_TOOL_NAME,
                arguments={"steps": [{"action": "click", "goal": "Click Save"}]},
                call_id="c-to",
            )
        )
    )
    assert res_to["status"] == "blocked"
    assert res_to["reason"] == "time_budget_exceeded"
    assert res_to["failed_step_index"] == 0
    assert res_to["ui_snapshot"] == _SAMPLE_XML

    # Input validation: empty steps, missing text, missing key rejected
    for bad_args in (
        {"steps": []},
        {"steps": [{"action": "type_text", "goal": "Type", "text": "   "}]},
        {"steps": [{"action": "press_key", "key": ""}]},
        {"steps": [{"action": "unknown", "goal": "Nope"}]},
    ):
        res_inv = json.loads(await tool_blk.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments=bad_args, call_id="c-inv")))
        assert res_inv["status"] == "unavailable"
        assert res_inv["reason"] == "invalid_input"

    # Pre-loop cancellation check propagates asyncio.CancelledError before executing anything
    class TaskCancelledError(Exception):
        pass

    def _cancel() -> None:
        raise TaskCancelledError("cancelled")

    harness_can = _FakeWindowsHarness(xml_sequence=[scrollable_xml])
    tool_can = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness_can, run_id="r-can", platform="windows"),
        decision_model=_FakeDecisionModel([]),
        cancellation_check=_cancel,
    )
    with pytest.raises(asyncio.CancelledError):
        await tool_can.invoke(ToolCall(name=DECISION_SUBGOAL_TOOL_NAME, arguments={"steps": [{"action": "click", "goal": "Click Save"}]}, call_id="c-can"))
    assert harness_can.capture_calls == 0


def test_windows_harness_decision_snapshot_cache_and_invalidation() -> None:
    from fsq_agent.drivers.windows._pywinauto import _windows_driver_tool

    class _FakeDriver:
        @_windows_driver_tool("uiSnapshot", description="Capture UI snapshot.")
        def ui_snapshot(self, params: WindowsUiSnapshotParams) -> dict[str, object]:
            _ = params
            return {"format": "xml", "xml": _SAMPLE_XML}

        @_windows_driver_tool("clickOn", description="Click a control.")
        def click_on(self, params: WindowsClickOnParams) -> dict[str, object]:
            _ = params
            return {"clicked": True}

    harness = WindowsHarness(driver=_FakeDriver())  # type: ignore[arg-type]
    assert harness.peek_cached_decision_snapshot() is None

    xml = harness.capture_decision_snapshot()
    assert xml == _SAMPLE_XML
    assert harness.peek_cached_decision_snapshot() == _SAMPLE_XML

    res_click = harness.invoke_action(
        ExecutableStep(step_id="s1", kind="action", action_name="click_on", params={"locator": {"control_type": "Button", "automation_id": "1"}}),
        HarnessContext(platform="windows"),
    )
    assert res_click.status == "passed"
    assert harness.peek_cached_decision_snapshot() is None

    res_snap = harness.invoke_action(
        ExecutableStep(step_id="s2", kind="observation", action_name="ui_snapshot", params={}),
        HarnessContext(platform="windows"),
    )
    assert res_snap.status == "passed"
    assert harness.peek_cached_decision_snapshot() == _SAMPLE_XML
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


@pytest.mark.asyncio
async def test_run_ui_subgoal_partial_progress_reports_failed_step_index() -> None:
    # Step 0 (press_key) succeeds; Step 1 (click) is blocked -> failed_step_index == 1 and step 0 is preserved in steps_executed
    ext = extract_candidates(_SAMPLE_XML)
    save_idx = str(next(c.idx for c in ext.candidates if c.title == "Save"))
    harness = _FakeWindowsHarness(xml_sequence=[_SAMPLE_XML])
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": save_idx},
                choice_confidences={"step_action": 0.92, "click_target": 0.65},
                choice_probabilities={},
            )
        ]
    )
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-part", platform="windows"), decision_model=dm)
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=DECISION_SUBGOAL_TOOL_NAME,
                arguments={
                    "steps": [
                        {"action": "press_key", "key": "^t"},
                        {"action": "click", "goal": "Click Save"},
                        {"action": "press_key", "key": "{ENTER}"},
                        {"action": "kill_app"},
                    ]
                },
                call_id="c-part",
            )
        )
    )
    assert res["status"] == "blocked"
    assert res["reason"] == "low_confidence"
    assert res["failed_step_index"] == 1
    assert res["remaining_steps_count"] == 2
    assert "run_ui_subgoal" in res["hint"]
    assert [s["action_name"] for s in res["steps_executed"]] == ["press_key"]
    assert res["ui_snapshot"] == _SAMPLE_XML


@pytest.mark.asyncio
async def test_run_ui_subgoal_does_not_inject_menu_settle_wait_between_click_and_menuitem() -> None:
    menu_xml = '<Window title="Edge"><Button title="Settings and more (Alt+F)" automation_id="view_1011" /><MenuItem title="Settings" class_name="MenuItemView" /></Window>'
    ext = extract_candidates(menu_xml)
    btn_idx = str(next(c.idx for c in ext.candidates if c.control_type == "Button"))
    item_idx = str(next(c.idx for c in ext.candidates if c.control_type == "MenuItem"))
    harness = _FakeWindowsHarness(xml_sequence=[menu_xml, menu_xml])
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": btn_idx},
                choice_confidences={"step_action": 0.99, "click_target": 0.99},
                choice_probabilities={},
            ),
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": item_idx},
                choice_confidences={"step_action": 0.98, "click_target": 0.99},
                choice_probabilities={},
            ),
        ]
    )
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-menu", platform="windows"), decision_model=dm)
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=DECISION_SUBGOAL_TOOL_NAME,
                arguments={
                    "steps": [
                        {"action": "click", "goal": "Click Settings and more"},
                        {"action": "click", "goal": "Click Settings"},
                    ]
                },
                call_id="c-menu",
            )
        )
    )
    assert res["status"] == "done"
    assert [s.action_name for s in harness.invoked_steps] == ["click_on", "click_on"]
    assert harness.invoked_steps[0].params["locator"] == {
        "control_type": "Button",
        "automation_id": "view_1011",
    }
    assert harness.invoked_steps[1].params["locator"] == {
        "control_type": "MenuItem",
        "title": "Settings",
    }


@pytest.mark.asyncio
async def test_run_ui_subgoal_enforces_decision_call_budget_cap() -> None:
    ext = extract_candidates(_SAMPLE_XML)
    save_idx = str(next(c.idx for c in ext.candidates if c.title == "Save"))
    harness = _FakeWindowsHarness()
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": save_idx},
                choice_confidences={"step_action": 0.95, "click_target": 0.95},
                choice_probabilities={},
            )
            for _ in range(26)
        ]
    )
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-cap", platform="windows"), decision_model=dm)
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=DECISION_SUBGOAL_TOOL_NAME,
                arguments={"steps": [{"action": "click", "goal": f"Click Save {i}"} for i in range(30)]},
                call_id="c-cap",
            )
        )
    )
    assert res["status"] == "blocked"
    assert res["reason"] == "decision_budget_exceeded"
    assert res["failed_step_index"] == 25
    assert res["remaining_steps_count"] == 4
    assert len(res["steps_executed"]) == len(dm.requests) == 25
    assert res["ui_snapshot"] == _SAMPLE_XML


def _execute_control(title: str, *, head: str = "click_target", confidence: float = 0.48) -> DecisionResult:
    idx = next(c.idx for c in extract_candidates(_SAMPLE_XML).candidates if c.title == title)
    return DecisionResult(
        noul_answers={},
        choice_answers={"step_action": "EXECUTE", head: str(idx)},
        choice_confidences={"step_action": confidence, head: 0.92},
        choice_probabilities={},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("confidence", [0.48, 0.35])
async def test_run_ui_subgoal_executes_despite_split_action_confidence(confidence: float) -> None:
    harness = _FakeWindowsHarness()
    dm = _FakeDecisionModel([_execute_control("Save", confidence=confidence)])
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-split", platform="windows"), decision_model=dm)
    res = json.loads(await tool.invoke(ToolCall(name=tool.name, arguments={"steps": [{"action": "click", "goal": "Click Save"}]}, call_id="split")))
    assert res["status"] == "done"
    assert harness.invoked_steps[0].params["locator"] == {"control_type": "Button", "automation_id": "1"}
    assert "matching" in dm.requests[0].questions[0].instructions


@pytest.mark.asyncio
async def test_run_ui_subgoal_dispatches_and_records_full_case(tmp_path: Path) -> None:
    from fsq_agent.config import Settings
    from fsq_agent.core import EvidenceRecorder
    from fsq_agent.execution import RecordingService
    from fsq_agent.models import HarnessSettings, ReportArtifact, Task, TaskResult, VerificationResult

    class AssertionHarness(_FakeWindowsHarness):
        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            result = super().invoke_action(step, context)
            if step.action_name == "assert_state":
                result.output = {
                    "text": {"attribute": "title", "operator": "equals", "expected": "Save", "actual": "Save"},
                    "enabled": True,
                    "checked": False,
                    "metadata": {"xml": "<PRIVATE_UI_TREE />"},
                }
            elif step.action_name in {"assert_visible", "assert_not_visible"}:
                result.output = None
            return result

    harness = AssertionHarness()
    edit = next(c.title for c in extract_candidates(_SAMPLE_XML).candidates if c.control_type == "Edit")
    dm = _FakeDecisionModel(
        [
            _execute_control("Save"),
            _execute_control(edit, head="type_text_target"),
            _execute_control("Save", head="assert_visible_target"),
            _execute_control("Save", head="assert_state_target"),
            _execute_control("Save", head="right_click_target"),
            _execute_control("Save", head="hover_target"),
        ]
    )
    recorder = EvidenceRecorder(run_id=tmp_path.name, output_dir=tmp_path)
    adapter = HarnessToolAdapter(harness, run_id=tmp_path.name, platform="windows", evidence_sink=recorder)
    tool = build_decision_subgoal_tool(harness_adapter=adapter, decision_model=dm)
    predicate = {"text": {"equals": "Save", "attribute": "title"}, "enabled": True, "checked": False}
    absent = {"title": "Deleted", "control_type": "Button"}
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={
                    "steps": [
                        {"action": "launch_app", "target": "Edge", "args": ["--new-window"], "wait_ms": 5000},
                        {"action": "wait", "duration_ms": 50},
                        {"action": "click", "goal": "Click Save"},
                        {"action": "type_text", "goal": "Enter text in the address bar", "text": "hello", "clear": False},
                        {"action": "press_key", "key": "{ENTER}"},
                        {"action": "assert_visible", "goal": "Save control"},
                        {"action": "assert_state", "goal": "Save control", "state": predicate},
                        {"action": "right_click", "goal": "Save control"},
                        {"action": "hover", "goal": "Save control"},
                        {"action": "assert_not_visible", "locator": absent},
                        {"action": "kill_app", "target": "Edge"},
                    ]
                },
                call_id="case",
            )
        )
    )
    assert res["status"] == "done", res
    assert res["remaining_steps_count"] == 0
    assert res["metrics"]["decision_calls"] == len(dm.requests) == 6
    assert [(s.action_name, s.kind) for s in harness.invoked_steps] == [
        ("launch_app", "setup"),
        ("wait_ms", "action"),
        ("wait_ms", "action"),
        ("click_on", "action"),
        ("type_text", "action"),
        ("press_key", "action"),
        ("assert_visible", "assertion"),
        ("assert_state", "assertion"),
        ("right_click_on", "action"),
        ("hover_on", "action"),
        ("assert_not_visible", "assertion"),
        ("kill_app", "teardown"),
    ]
    launch, wait, _, click, typed, _, visible, state, right, hover, negative, kill = harness.invoked_steps
    assert launch.params == {"extra_args": ["--new-window"]}
    assert wait.params == {"duration_ms": 5000}
    assert typed.params["clear"] is False
    assert visible.params == right.params == hover.params == click.params
    assert state.params == {"locator": click.params["locator"], **predicate}
    assert negative.params == {"locator": absent}
    assert kill.params == {}
    visible_record, state_record, absent_record = (res["steps_executed"][i] for i in (6, 7, 10))
    assert visible_record["predicate"] == {"visible": True}
    assert absent_record["predicate"] == {"visible": False}
    assert "observed" not in visible_record
    assert "observed" not in absent_record
    assert state_record["predicate"] == predicate
    assert state_record["observed"] == {
        "text": {"attribute": "title", "operator": "equals", "expected": "Save", "actual": "Save"},
        "enabled": True,
        "checked": False,
    }
    recorder.write_manifest()
    task = Task(description="Exercise Windows full-case recording", planning_reference_kind="goal", planning_reference_text="Exercise Windows controls")
    recording = RecordingService().record(
        run_dir=tmp_path,
        task=task,
        result=TaskResult(
            task_id=task.id,
            status="success",
            steps=[],
            verification=VerificationResult(status="success", summary="Completed"),
            report=ReportArtifact(run_id=tmp_path.name, path=tmp_path / "report.md"),
        ),
        settings=Settings(harness=HarnessSettings(platform="windows")),
        publication_directory=None,
    )
    assert recording.status == "recorded", recording
    path = recording.recorded_case_path
    assert path is not None
    _, commands = yaml.safe_load_all(path.read_text(encoding="utf-8"))
    assert commands == [
        {"launchApp": launch.params},
        {"waitMs": {"duration_ms": 5000}},
        {"clickOn": click.params},
        {"typeText": typed.params},
        {"pressKey": {"key": "{ENTER}"}},
        {"assertVisible": visible.params},
        {"assertState": state.params},
        {"rightClickOn": right.params},
        {"hoverOn": hover.params},
        {"assertNotVisible": negative.params},
        {"killApp": kill.params},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "optional", "capability_status", "failure", "output", "observed"),
    [
        (
            "assert_state",
            True,
            "passed",
            None,
            {"matched": False, "optional": True, "field": "checked", "expected": True, "actual": False},
            {
                "matched": False,
                "optional": True,
                "field": "checked",
                "expected": True,
                "actual": False,
            },
        ),
        (
            "assert_state",
            False,
            "failed",
            "assertion_error",
            {"field": "text", "attribute": "value", "state": "value", "actual": "not Save"},
            {
                "field": "text",
                "attribute": "value",
                "state": "value",
                "actual": "not Save",
            },
        ),
        ("assert_state", False, "passed", None, {"text": {"sensitive": True, "actual": "protected"}}, {"text": {"actual": "***"}}),
        ("assert_state", False, "passed", None, {"ok": True}, None),
        ("assert_visible", False, "passed", None, {"ok": True}, None),
        ("assert_visible", False, "passed", None, {"visible": True}, {"visible": True}),
        ("assert_visible", False, "failed", "action_error", None, None),
        ("assert_not_visible", False, "failed", "assertion_error", None, None),
        ("assert_not_visible", False, "failed", "assertion_error", {"visible": True}, {"visible": True}),
    ],
)
async def test_run_ui_subgoal_keeps_assertion_evidence_without_inventing_matches(action, optional, capability_status, failure, output, observed) -> None:
    class AssertionHarness(_FakeWindowsHarness):
        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            self.invoked_steps.append(step)
            return HarnessActionResult(status=capability_status, action_name=step.action_name, failure_category=failure, output=output)

    harness = AssertionHarness()
    dm = _FakeDecisionModel([_execute_control("Save", head=f"{action}_target")])
    tool = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness, run_id="assert", platform="windows"),
        decision_model=dm,
        snapshot_retry_delay_seconds=0.0,
    )
    if action == "assert_not_visible":
        step = {"action": action, "locator": {"title": "Save"}}
    else:
        step = {"action": action, "goal": "Save"}
        if action == "assert_state":
            step["state"] = {"text": {"contains": "Save", "attribute": "value"}, "checked": True, "optional": optional}
    result = json.loads(await tool.invoke(ToolCall(name=tool.name, arguments={"steps": [step]}, call_id="assert")))
    (record,) = result["steps_executed"]
    assert [s.action_name for s in harness.invoked_steps] == [action]
    assert record["status"] == capability_status
    assert record.get("failure_category") == failure
    assert record.get("observed") == observed
    if capability_status == "failed":
        assert result["ui_snapshot"] == _SAMPLE_XML


@pytest.mark.asyncio
async def test_run_ui_subgoal_redacts_assertion_text_before_clipping() -> None:
    from fsq_agent.core import RuntimeSecretStore
    from fsq_agent.models import RuntimeSecretSettings

    test_value = 'PRIVATE_BEGIN"\\\né_PRIVATE_END'
    prefix = "x" * 245
    runtime_secrets = RuntimeSecretSettings()
    runtime_secrets.set_values({"TEST_ACCOUNT_PASSWORD": test_value})

    class AssertionHarness(_FakeWindowsHarness):
        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            result = super().invoke_action(step, context)
            result.output = {"text": {"attribute": "value", "operator": "contains", "expected": prefix + test_value, "actual": prefix + test_value + "y" * 1000}}
            return result

    harness = AssertionHarness()
    adapter = HarnessToolAdapter(harness, run_id="assert", platform="windows", runtime_secret_store=RuntimeSecretStore.from_settings(runtime_secrets))
    tool = build_decision_subgoal_tool(
        harness_adapter=adapter,
        decision_model=_FakeDecisionModel([_execute_control("Save", head="assert_state_target")]),
        runtime_secret_values=(test_value,),
    )
    arguments = {"steps": [{"action": "assert_state", "goal": "Save", "state": {"text": {"attribute": "value", "contains": prefix + test_value}}}]}
    result = json.loads(await tool.invoke(ToolCall(name=tool.name, arguments=arguments, call_id="assert")))
    (record,) = result["steps_executed"]
    assert harness.invoked_steps[0].params["text"]["contains"] == prefix + test_value
    assert record["predicate"]["text"]["contains"] == prefix + "***"
    assert record["observed"]["text"]["expected"] == prefix + "***"
    actual = record["observed"]["text"]["actual"]
    assert actual.startswith(prefix + "***")
    assert actual.endswith("...")
    assert len(actual) <= 259


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "expected_title", "private_marker", "completion_name"),
    [
        (r'{"s\u0065nsitive":true,"value":"NESTED_ENCODED_PRIVATE"}', "[redacted]", "NESTED_ENCODED_PRIVATE", "run_ui_subgoal"),
        (r'Driver report: {"url":"https:\/\/example.test\/?%74oken=SYNTHETIC_URL_VALUE"}', "[redacted]", "SYNTHETIC_URL_VALUE", "run_ui_subgoal"),
        (r'{"url":  "https://example.test/?q=two%20words&label=%7e"}', r'{"url":  "https://example.test/?q=two%20words&label=%7e"}', None, "run_ui_subgoal"),
        (r'{"label":  "\u0061", "label": "other"}', r'{"label":  "\u0061", "label": "other"}', None, "run_ui_subgoal"),
        (r'{"label":{"t\u006fken":"DISCARDED_PRIVATE"}, "label":"other"}', "[redacted]", "DISCARDED_PRIVATE", "run_ui_subgoal"),
        pytest.param("Safe observation", "Safe observation", None, None, id="attributed-without-name"),
        pytest.param("Safe observation", None, None, "other_tool", id="attributed-with-conflicting-name"),
    ],
)
async def test_subgoal_callback_persists_safe_late_evidence_in_verifier_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, title: str, expected_title: str | None, private_marker: str | None, completion_name: str | None
) -> None:
    from fsq_agent.adapters.coding_agent import DefaultCodingAgentRuntime
    from fsq_agent.adapters.coding_agent import _runtime as runtime_module
    from fsq_agent.agent._events import RunEventEmitter
    from fsq_agent.agent_engine import AgentEvent, AgentRequest, AgentResult
    from fsq_agent.config import Settings
    from fsq_agent.core.evidence import EvidenceRecorder
    from fsq_agent.models import AgentFinalOutput, HarnessSettings, KnowledgeBundle, RunExecutionContext, Task
    from fsq_agent.observation import ExecutionLogger

    if private_marker == "NESTED_ENCODED_PRIVATE":
        title = "Driver report: " + json.dumps({"wrapped": json.dumps({"inner": title})})

    class AssertionHarness(_FakeWindowsHarness):
        def close(self) -> None:
            pass

        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            result = super().invoke_action(step, context)
            if step.action_name == "assert_state":
                result.output = {
                    "text": {"attribute": "title", "operator": "contains", "expected": "Save", "actual": "Save FINAL_OBSERVATION"},
                    "title": title,
                }
            return result

    class Session:
        def get_model(self):
            return object()

        def get_decision_model(self):
            if expected_title is None:
                return _FakeDecisionModel([DecisionResult(noul_answers={}, choice_answers={"step_action": "BLOCKED"}, choice_confidences={"step_action": 0.95}, choice_probabilities={})])
            return _FakeDecisionModel([_execute_control("Save", head="assert_state_target")])

        async def close(self):
            pass

    class ToolFactory:
        def build_tools(self, **kwargs):
            return []

    requests: list[AgentRequest] = []
    outputs: list[str] = []

    class Engine:
        async def run(self, model, request, *, on_event=None):
            if request.tools:
                tool = next(binding for binding in request.tools if binding.name == "run_ui_subgoal")
                if completion_name is not None:
                    await on_event(AgentEvent(kind="tool_called", tool_name=tool.name, call_id="queue", arguments=arguments))
                output = await tool.invoke(ToolCall(name=tool.name, arguments=arguments, call_id="queue"))
                outputs.append(output)
                await on_event(AgentEvent(kind="tool_output", tool_name=completion_name, call_id="queue", output=output))
            else:
                requests.append(request)
            return AgentResult(final_output=AgentFinalOutput(status="success", summary="Verified."))

    monkeypatch.setattr(runtime_module, "build_model_provider_session", lambda _: Session())
    agent_runtime = AgentRuntimeSettings(provider="azure_openai")
    agent_runtime.base_url = "https://example.test/openai/v1/"
    agent_runtime.model = "test"
    agent_runtime.api_key = "dummy"
    settings = Settings(harness=HarnessSettings(platform="windows"), agent_runtime=agent_runtime)
    settings.harness.windows.app_path = tmp_path / "fake.exe"
    settings.harness.windows.app_path.touch()
    run_id = "track2"
    task = Task(id="verify", description="Check the last assertion.")
    settings.output.runs_dir = tmp_path
    settings.execution.post_action_delay_seconds.platform = 0
    snapshot_sentinel = "SYNTHETIC_RECOVERY_SNAPSHOT"
    snapshot = _SAMPLE_XML if expected_title is not None else f'<Window title="{snapshot_sentinel}"><Button title="Save" /></Window>'
    runtime = DefaultCodingAgentRuntime(settings, ToolFactory(), lambda _: AssertionHarness(xml_sequence=[snapshot]), engine=Engine())
    prefix_steps = [
        {"action": "launch_app", "target": "Configured app " + "x" * 2300},
        *[{"action": "press_key", "key": "{TAB}"} for _ in range(10)],
    ]
    arguments = {
        "capture_final_snapshot": True,
        "steps": [
            *(prefix_steps if expected_title is not None else []),
            {"action": "assert_state", "goal": "Save", "state": {"text": {"attribute": "title", "contains": "Save"}}},
        ],
    }
    emitter = RunEventEmitter(ExecutionLogger(tmp_path))
    run_dir = tmp_path / run_id
    await runtime.run_task(
        task,
        KnowledgeBundle(),
        [],
        run_id,
        emitter.emit,
        context=RunExecutionContext(run_id=run_id, run_dir=run_dir, platform="windows"),
        evidence_sink=EvidenceRecorder(run_id=run_id, output_dir=run_dir),
    )
    (raw,) = outputs
    if expected_title is None:
        assert len(raw) < 1000
    else:
        assert len(raw) > 2000
    assert json.loads(raw)["ui_snapshot"] == snapshot
    events_path = tmp_path / run_id / "events.jsonl"
    persisted = events_path.read_text(encoding="utf-8")
    if private_marker:
        assert private_marker not in persisted
    completion = next(event for line in persisted.split("\n") if line and (event := json.loads(line))["type"] == "tool_call_completed")
    if expected_title is not None:
        assert completion["tool_name"] == "run_ui_subgoal"
        assert completion["payload"]["decision_subgoal_completion"] is True
        assert len(completion["tool_output_preview"]) <= 1003
        assert "FINAL_OBSERVATION" not in completion["tool_output_preview"]
    else:
        assert snapshot_sentinel not in persisted
        assert completion["tool_output_preview"] is None
        assert not completion["payload"]
    assert "ui_snapshot" not in completion["payload"]
    (result,) = await runtime.run_verification(task, [], run_id, events_path)
    assert result.status == "success"
    (request,) = requests
    assert not request.tools
    if private_marker:
        assert private_marker not in request.input
    evidence = json.loads(request.input)
    assert evidence["artifacts"] == []
    (record,) = evidence["tool_calls"]
    if expected_title is None:
        assert snapshot_sentinel not in request.input
        assert "steps_executed" not in record
        return
    steps = record["steps_executed"]
    assert [step["step_index"] for step in steps] == list(range(12))
    assert steps[-1]["observed"]["text"]["actual"] == "Save FINAL_OBSERVATION"
    assert steps[-1]["observed"]["title"] == expected_title


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "failure", "metadata", "observed"),
    [
        ("failed", "assertion_error", {"match_count": 3, "visible_match_count": 2, "params": {"raw": "not evidence"}}, {"match_count": 3, "visible_match_count": 2}),
        ("failed", "assertion_error", {"match_count": True, "visible_match_count": -1}, None),
        ("passed", None, {}, None),
    ],
)
async def test_subgoal_assert_not_visible_projects_only_reported_counts(status, failure, metadata, observed) -> None:
    from fsq_agent.adapters.coding_agent import DefaultCodingAgentRuntime
    from fsq_agent.agent_engine import AgentEvent
    from fsq_agent.config import Settings

    class AssertionHarness(_FakeWindowsHarness):
        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            return HarnessActionResult(status=status, action_name=step.action_name, failure_category=failure, metadata=metadata)

    adapter = HarnessToolAdapter(AssertionHarness(), run_id="absence", platform="windows")
    tool = build_decision_subgoal_tool(harness_adapter=adapter, decision_model=_FakeDecisionModel([]))
    arguments = {"steps": [{"action": "assert_not_visible", "locator": {"title": "Save"}}]}
    raw = await tool.invoke(ToolCall(name=tool.name, arguments=arguments, call_id="absence"))
    runtime = DefaultCodingAgentRuntime(Settings(), object())
    event = runtime._map_stream_event(AgentEvent(kind="tool_output", tool_name=tool.name, call_id="absence", output=raw), "absence", "verify", decision_subgoal_call=True)
    assert event is not None
    for payload in (json.loads(raw), event.payload):
        (record,) = payload["steps_executed"]
        assert record["predicate"] == {"visible": False}
        assert record["status"] == status
        assert record.get("observed") == observed


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ['{ "mode": "first" }', r'{"mode":"\u00e9"}', '{ "mode": "é" }', '[ "first", {"mode": "second"} ]'])
async def test_subgoal_keeps_exact_safe_json_equality_evidence(literal: str) -> None:
    from fsq_agent.adapters.coding_agent import DefaultCodingAgentRuntime
    from fsq_agent.agent_engine import AgentEvent
    from fsq_agent.config import Settings

    class AssertionHarness(_FakeWindowsHarness):
        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            result = super().invoke_action(step, context)
            result.output = {"text": {"attribute": "value", "operator": "equals", "expected": literal, "actual": literal}}
            return result

    tool = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(AssertionHarness(), run_id="literal", platform="windows"),
        decision_model=_FakeDecisionModel([_execute_control("Save", head="assert_state_target")]),
    )
    arguments = {"steps": [{"action": "assert_state", "goal": "Save", "state": {"text": {"attribute": "value", "equals": literal}}}]}
    raw = await tool.invoke(ToolCall(name=tool.name, arguments=arguments, call_id="literal"))
    runtime = DefaultCodingAgentRuntime(Settings(), object())
    event = runtime._map_stream_event(AgentEvent(kind="tool_output", tool_name=tool.name, call_id="literal", output=raw), "literal", "verify", decision_subgoal_call=True)
    assert event is not None
    for payload in (json.loads(raw), event.payload):
        (record,) = payload["steps_executed"]
        assert record["predicate"]["text"]["equals"] == literal
        assert record["observed"]["text"]["expected"] == literal
        assert record["observed"]["text"]["actual"] == literal


def test_run_ui_subgoal_schema_requires_every_object_property() -> None:
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(_FakeWindowsHarness(), run_id="r-schema", platform="windows"), decision_model=_FakeDecisionModel([]))
    assert tool.strict is True
    schemas = [tool.parameters_schema]
    while schemas:
        schema = schemas.pop()
        if isinstance(schema, list):
            schemas.extend(schema)
        elif isinstance(schema, dict):
            if "properties" in schema:
                assert set(schema["required"]) == set(schema["properties"])
                assert schema["additionalProperties"] is False
            schemas.extend(schema.values())


@pytest.mark.asyncio
async def test_run_ui_subgoal_preserves_launch_when_its_wait_fails() -> None:
    harness = _FakeWindowsHarness(fail_action="wait_ms")
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-launch", platform="windows"), decision_model=_FakeDecisionModel([]))
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={"steps": [{"action": "launch_app", "target": "Edge", "wait_ms": 50}, {"action": "kill_app"}]},
                call_id="launch-wait",
            )
        )
    )
    assert res["status"] == "blocked"
    assert res["failed_step_index"] == 0
    assert res["remaining_steps_count"] == 1
    assert [(step["action_name"], step["status"]) for step in res["steps_executed"]] == [("launch_app", "passed"), ("wait_ms", "failed")]
    assert "do not relaunch" in res["hint"]


@pytest.mark.asyncio
async def test_run_ui_subgoal_blocks_when_retries_leave_no_candidate() -> None:
    harness = _FakeWindowsHarness(xml_sequence=['<Window title="Edge"><Text title="No editable controls" /></Window>'])
    wait = DecisionResult(noul_answers={}, choice_answers={"step_action": "WAIT"}, choice_confidences={"step_action": 0.45}, choice_probabilities={})
    dm = _FakeDecisionModel([wait, wait])
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-empty", platform="windows"), decision_model=dm)
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={"steps": [{"action": "type_text", "goal": "Address bar", "text": "hello"}]},
                call_id="empty",
            )
        )
    )
    assert res["status"] == "blocked"
    assert res["reason"] == "step_retries_exhausted"
    assert len(dm.requests) == 2
    assert [step.action_name for step in harness.invoked_steps] == ["wait_ms", "wait_ms"]


@pytest.mark.asyncio
async def test_run_ui_subgoal_does_not_execute_a_nonmatching_singleton() -> None:
    xml = '<Window title="Edge"><Edit title="Search" /></Window>'
    response = DecisionResult(
        noul_answers={},
        choice_answers={"step_action": "EXECUTE", "type_text_target": "NO_MATCH"},
        choice_confidences={"step_action": 0.35, "type_text_target": 0.99},
        choice_probabilities={},
    )
    dm = _FakeDecisionModel([response])
    harness = _FakeWindowsHarness(xml_sequence=[xml])
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-singleton", platform="windows"), decision_model=dm)
    res = json.loads(await tool.invoke(ToolCall(name=tool.name, arguments={"steps": [{"action": "type_text", "goal": "Email address field", "text": "hello"}]}, call_id="singleton")))
    assert res["status"] == "blocked"
    assert res["reason"] == "low_confidence"
    target_question = next(question for question in dm.requests[0].questions if question.name == "type_text_target")
    assert len(target_question.choices) == 2
    assert "NO_MATCH" in target_question.choices
    assert not harness.invoked_steps


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_step",
    [
        {"action": "type_text", "goal": "Address bar", "text": "SECRET_NAME", "textType": "runtimeSecret"},
        {"action": "kill_app", "args": ["--new-window"]},
        {"action": "launch_app", "target": "Edge", "wait_ms": 5001},
        {"action": "assert_not_visible", "locator": {"title": "Deleted", "index": None}},
    ],
)
async def test_run_ui_subgoal_rejects_malformed_queue_before_dispatch(bad_step: dict[str, Any]) -> None:
    harness = _FakeWindowsHarness()
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-input", platform="windows"), decision_model=_FakeDecisionModel([]))
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={"steps": [{"action": "press_key", "key": "{ENTER}"}, bad_step, {"action": "kill_app"}]},
                call_id="invalid-queue",
            )
        )
    )
    assert res["status"] == "unavailable"
    assert res["reason"] == "invalid_input"
    assert res["failed_step_index"] == 1
    assert res["remaining_steps_count"] == 1
    assert not harness.invoked_steps


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_arguments", ["[]", '{"extra": null}', '{"capture_final_snapshot": "false"}'])
async def test_run_ui_subgoal_malformed_tool_call_allows_corrected_call(invalid_arguments: str) -> None:
    harness = _FakeWindowsHarness()
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-input", platform="windows"), decision_model=_FakeDecisionModel([]))
    invalid = json.loads(await _invoke_tool(tool, {"arguments": invalid_arguments, "call_id": "invalid"}))
    assert invalid["status"] == "unavailable"
    assert invalid["reason"] == "invalid_input"
    assert "No steps ran" in invalid["hint"]
    assert not harness.invoked_steps
    corrected = json.loads(await _invoke_tool(tool, {"arguments": '{"steps": [{"action": "press_key", "key": "{ENTER}"}]}', "call_id": "corrected"}))
    assert corrected["status"] == "done"
    assert [step.action_name for step in harness.invoked_steps] == ["press_key"]


# ---------------------------------------------------------------------------
# 5. Replay-invariance, XML helpers, subgoal hardening, and verifier evidence
# ---------------------------------------------------------------------------


def _assert_unique_in_xml(xml: str, locator: dict[str, Any]) -> None:
    root = _parse_xml(xml)
    assert _count_matches(root, _build_parent_map(root), locator) == 1


def test_dual_frame_replay_invariance_edge_history_positional_id_and_timestamp() -> None:
    frame1 = """
    <Window title="History - Microsoft Edge">
      <Tree title="History">
        <TreeItem title="Apple, 3:20\u202fPM, https://www.apple.com/" automation_id="list-item-0" />
        <TreeItem title="Bing, 3:18\u202fPM, https://www.bing.com/" automation_id="list-item-1" />
      </Tree>
    </Window>
    """.strip()
    frame2 = """
    <Window title="History - Microsoft Edge">
      <Tree title="History">
        <TreeItem title="Microsoft, 4:10\u202fPM, https://www.microsoft.com/" automation_id="list-item-0" />
        <TreeItem title="Apple, 4:05\u202fPM, https://www.apple.com/" automation_id="list-item-1" />
        <TreeItem title="Bing, 3:55\u202fPM, https://www.bing.com/" automation_id="list-item-2" />
      </Tree>
    </Window>
    """.strip()

    extracted = extract_candidates(frame1)
    apple_idx = next(c.idx for c in extracted.candidates if c.title and c.title.startswith("Apple,"))
    locator = compile_stable_locator(frame1, apple_idx)
    assert locator == {"control_type": "TreeItem", "title_re": r"^Apple,.*https://www\.apple\.com/$"}
    assert "automation_id" not in locator
    WindowsLocator.model_validate(locator)
    _assert_unique_in_xml(frame1, locator)
    _assert_unique_in_xml(frame2, locator)


def test_dual_frame_replay_invariance_stable_non_positional_automation_id() -> None:
    frame1 = '<Window title="Microsoft Edge"><Button title="Downloads (1 active)" automation_id="view_1011" /></Window>'
    frame2 = '<Window title="Microsoft Edge"><Button title="Downloads (Completed)" automation_id="view_1011" /></Window>'

    locator = compile_stable_locator(frame1, 0)
    assert locator == {"control_type": "Button", "automation_id": "view_1011"}
    WindowsLocator.model_validate(locator)
    _assert_unique_in_xml(frame1, locator)
    _assert_unique_in_xml(frame2, locator)


def test_dual_frame_replay_invariance_dynamic_urls_dates_and_readouts() -> None:
    frame1 = """
    <Window title="Microsoft Edge">
      <Tree title="History - Today - 14.2 MB">
        <TreeItem title="Search, 3:20\u202fPM, https://www.bing.com/search?q=cat&amp;cvid=abc123&amp;form=QBLH" automation_id="list-item-0" />
        <TreeItem title="Release Notes - Jan 15, 2026 - 42%" automation_id="row-1" />
        <TreeItem title="Backup 01/15/2026 (2.4 GB)" automation_id="item_2" />
        <TreeItem title="Visited 5 mins ago - Docs" automation_id="tree-item-3" />
      </Tree>
    </Window>
    """.strip()
    frame2 = """
    <Window title="Microsoft Edge">
      <Tree title="History - Yesterday - 28.9 MB">
        <TreeItem title="Search, 9:05\u202fAM, https://www.bing.com/search?q=cat&amp;cvid=zzz999&amp;form=QBLH" automation_id="list-item-1" />
        <TreeItem title="Release Notes - Feb 2, 2026 - 98%" automation_id="row-2" />
        <TreeItem title="Backup 12/31/2026 (9.1 GB)" automation_id="item_3" />
        <TreeItem title="Visited 2 hours ago - Docs" automation_id="tree-item-4" />
      </Tree>
    </Window>
    """.strip()

    extracted = extract_candidates(frame1)
    for cand in extracted.candidates:
        if cand.control_type != "TreeItem":
            continue
        loc = compile_stable_locator(frame1, cand.idx)
        assert loc is not None
        assert "title_re" in loc
        assert "automation_id" not in loc
        WindowsLocator.model_validate(loc)
        _assert_unique_in_xml(frame1, loc)
        _assert_unique_in_xml(frame2, loc)


def test_compile_stable_locator_positional_id_fallback_when_unnamed() -> None:
    xml = '<Window title="Edge"><List title="Items"><ListItem automation_id="list-item-0" /><ListItem automation_id="list-item-1" /></List></Window>'
    extracted = extract_candidates(xml)
    first_item = next(c for c in extracted.candidates if c.automation_id == "list-item-0")
    loc = compile_stable_locator(xml, first_item.idx)
    assert loc == {"control_type": "ListItem", "automation_id": "list-item-0"}
    WindowsLocator.model_validate(loc)


def test_extract_sibling_position_and_window_context() -> None:
    xml = """
    <Window title="Microsoft Edge">
      <Tab title="Tab strip">
        <TabItem title="New tab" />
        <TabItem title="Apple - Official Site" selected="true" />
        <TabItem title="Settings" />
      </Tab>
      <List title="Suggestions">
        <ListItem title="cat" />
        <ListItem title="cats movie" />
        <ListItem title="cat videos" />
      </List>
      <Button title="Refresh" />
    </Window>
    """.strip()
    extracted = extract_candidates(xml)
    first_suggestion = next(c for c in extracted.candidates if c.title == "cat")
    second_suggestion = next(c for c in extracted.candidates if c.title == "cats movie")
    refresh_btn = next(c for c in extracted.candidates if c.title == "Refresh")

    assert extract_sibling_position(xml, first_suggestion.idx) == {
        "index": 1,
        "total": 3,
        "parent_type": "List",
        "parent_title": "Suggestions",
    }
    assert extract_sibling_position(xml, second_suggestion.idx) == {
        "index": 2,
        "total": 3,
        "parent_type": "List",
        "parent_title": "Suggestions",
    }
    assert extract_sibling_position(xml, refresh_btn.idx) is None

    assert extract_window_context(xml) == {
        "tab_count": 3,
        "selected_tab_index": 2,
        "selected_tab_title": "Apple - Official Site",
    }
    assert extract_window_context('<Window title="Notepad"><Edit title="Text Editor" /></Window>') is None


@pytest.mark.asyncio
async def test_run_ui_subgoal_press_key_scope_desktop_window_and_validation() -> None:
    harness = _FakeWindowsHarness()
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-scope", platform="windows"), decision_model=_FakeDecisionModel([]))
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={
                    "steps": [
                        {"action": "press_key", "key": "{VK_LWIN down}s{VK_LWIN up}", "scope": "desktop"},
                        {"action": "press_key", "key": "{ENTER}", "scope": "window"},
                        {"action": "press_key", "key": "{TAB}"},
                    ]
                },
                call_id="scope-ok",
            )
        )
    )
    assert res["status"] == "done"
    assert [step.params for step in harness.invoked_steps] == [
        {"key": "{VK_LWIN down}s{VK_LWIN up}", "scope": "desktop"},
        {"key": "{ENTER}", "scope": "window"},
        {"key": "{TAB}"},
    ]

    bad = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={"steps": [{"action": "press_key", "key": "{ENTER}", "scope": "global"}]},
                call_id="scope-bad",
            )
        )
    )
    assert bad["status"] == "unavailable"
    assert bad["reason"] == "invalid_input"


@pytest.mark.asyncio
async def test_run_ui_subgoal_reuses_snapshot_cache_across_consecutive_readonly_assertions() -> None:
    xml = '<Window title="Edge"><Button title="Save" automation_id="saveBtn" /></Window>'
    harness = _FakeWindowsHarness(xml_sequence=[xml])
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "assert_visible_target": "0"},
                choice_confidences={"step_action": 0.99, "assert_visible_target": 0.99},
                choice_probabilities={},
            ),
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "assert_state_target": "0"},
                choice_confidences={"step_action": 0.99, "assert_state_target": 0.99},
                choice_probabilities={},
            ),
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": "0"},
                choice_confidences={"step_action": 0.99, "click_target": 0.99},
                choice_probabilities={},
            ),
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "assert_visible_target": "0"},
                choice_confidences={"step_action": 0.99, "assert_visible_target": 0.99},
                choice_probabilities={},
            ),
        ]
    )
    tool = build_decision_subgoal_tool(harness_adapter=HarnessToolAdapter(harness, run_id="r-cache", platform="windows"), decision_model=dm)
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={
                    "steps": [
                        {"action": "assert_visible", "goal": "Save button"},
                        {"action": "assert_state", "goal": "Save button", "state": {"enabled": True}},
                        {"action": "click", "goal": "Save button"},
                        {"action": "assert_visible", "goal": "Save button"},
                    ]
                },
                call_id="readonly-cache",
            )
        )
    )
    assert res["status"] == "done"
    # Step 0 captures snapshot once; Step 1 (assert_state) and Step 2 (click) reuse cached XML; Step 2 (mutating) invalidates it so Step 3 captures a 2nd snapshot.
    assert harness.capture_calls == 2


@pytest.mark.asyncio
async def test_run_ui_subgoal_retries_transient_grounded_failure_and_succeeds() -> None:
    xml = '<Window title="Edge"><Button title="Save" automation_id="saveBtn" /></Window>'

    class FlakyHarness(_FakeWindowsHarness):
        def __init__(self) -> None:
            super().__init__(xml_sequence=[xml, xml])
            self.click_attempts = 0

        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            self.invoked_steps.append(step)
            self._cached_xml = None
            if step.action_name == "click_on":
                self.click_attempts += 1
                if self.click_attempts == 1:
                    return HarnessActionResult(
                        status="failed",
                        action_name=step.action_name,
                        failure_category="target_resolution_error",
                        error_message="Transient UIA lookup miss",
                    )
            return HarnessActionResult(status="passed", action_name=step.action_name, output={"ok": True})

    harness = FlakyHarness()
    choose_save = DecisionResult(
        noul_answers={},
        choice_answers={"step_action": "EXECUTE", "click_target": "0"},
        choice_confidences={"step_action": 0.99, "click_target": 0.99},
        choice_probabilities={},
    )
    dm = _FakeDecisionModel([choose_save, choose_save])
    tool = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness, run_id="r-retry", platform="windows"),
        decision_model=dm,
        snapshot_retry_delay_seconds=0.0,
    )
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={"steps": [{"action": "click", "goal": "Save button"}]},
                call_id="retry-ok",
            )
        )
    )
    assert res["status"] == "done"
    assert harness.click_attempts == 2
    assert [(s["action_name"], s["status"]) for s in res["steps_executed"]] == [("click_on", "failed"), ("click_on", "passed")]


@pytest.mark.asyncio
async def test_run_ui_subgoal_emits_and_projects_redacted_verifier_evidence() -> None:
    sentinel = "PRIVATE_VALUE_99"
    xml = f"""
    <Window title="Microsoft Edge">
      <Tab title="Tabs">
        <TabItem title="Tab 1 {sentinel}" selected="true" />
        <TabItem title="Tab 2" />
      </Tab>
      <List title="Suggestions {sentinel}">
        <ListItem title="cat" />
        <ListItem title="cats" />
      </List>
    </Window>
    """.strip()
    harness = _FakeWindowsHarness(xml_sequence=[xml])
    extracted = extract_candidates(xml)
    cat_idx = next(c.idx for c in extracted.candidates if c.title == "cat")
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": str(cat_idx)},
                choice_confidences={"step_action": 0.99, "click_target": 0.99},
                choice_probabilities={},
            )
        ]
    )
    tool = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness, run_id="r-ev", platform="windows"),
        decision_model=dm,
        runtime_secret_values=(sentinel,),
    )
    raw = await tool.invoke(
        ToolCall(
            name=tool.name,
            arguments={
                "steps": [
                    {"action": "launch_app", "target": "Edge", "args": ["--inprivate", f"--flag={sentinel}"]},
                    {"action": "click", "goal": "top cat suggestion"},
                    {"action": "assert_not_visible", "locator": {"title": "Apple", "parent_title": "History"}},
                ]
            },
            call_id="ev-test",
        )
    )
    payload = json.loads(raw)
    assert payload["status"] == "done"
    assert payload["steps_executed"][0]["extra_args"] == ["--inprivate", "--flag=***"]
    assert payload["steps_executed"][1]["sibling_position"]["parent_title"] == "Suggestions ***"
    assert payload["steps_executed"][1]["window_context"]["selected_tab_title"] == "Tab 1 ***"

    projected = project_subgoal_completion(payload, (sentinel,))
    assert sentinel not in json.dumps(projected)
    launch_rec, click_rec, absent_rec = projected["steps_executed"]
    assert launch_rec["extra_args"] == ["--inprivate", "--flag=***"]
    assert click_rec["sibling_position"] == {
        "index": 1,
        "total": 2,
        "parent_type": "List",
        "parent_title": "Suggestions ***",
    }
    assert click_rec["window_context"] == {
        "tab_count": 2,
        "selected_tab_index": 1,
        "selected_tab_title": "Tab 1 ***",
    }
    assert absent_rec["observed"]["search_scope"] == "descendants"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_category", ["action_error", "assertion_error", "timeout_error", "cancelled"])
async def test_run_ui_subgoal_does_not_retry_non_allowlisted_grounded_failures(failure_category: str) -> None:
    xml = '<Window title="Edge"><Button title="Save" automation_id="saveBtn" /></Window>'

    class FailingHarness(_FakeWindowsHarness):
        def invoke_action(self, step: Any, context: HarnessContext) -> HarnessActionResult:
            self.invoked_steps.append(step)
            self._cached_xml = None
            return HarnessActionResult(
                status="failed",
                action_name=step.action_name,
                failure_category=failure_category,
                error_message=f"Failed with {failure_category}",
            )

    harness = FailingHarness(xml_sequence=[xml, xml])
    choose_save = DecisionResult(
        noul_answers={},
        choice_answers={"step_action": "EXECUTE", "click_target": "0"},
        choice_confidences={"step_action": 0.99, "click_target": 0.99},
        choice_probabilities={},
    )
    dm = _FakeDecisionModel([choose_save, choose_save, choose_save])
    tool = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness, run_id=f"r-no-retry-{failure_category}", platform="windows"),
        decision_model=dm,
        snapshot_retry_delay_seconds=0.0,
    )
    res = json.loads(
        await tool.invoke(
            ToolCall(
                name=tool.name,
                arguments={"steps": [{"action": "click", "goal": "Save button"}]},
                call_id=f"no-retry-{failure_category}",
            )
        )
    )
    assert res["status"] == "blocked"
    assert res["reason"] == "step_failed"
    assert len(harness.invoked_steps) == 1
    assert len(res["steps_executed"]) == 1
    assert len(dm.requests) == 1


@pytest.mark.asyncio
async def test_subgoal_redacts_secrets_spanning_past_80_chars_before_clipping() -> None:
    spanning_sentinel = "SPANNING_PRIVATE_PAST_80_CHARS"
    prefix = "a" * 70
    xml = f"""
    <Window title="Microsoft Edge">
      <Tab title="Tabs">
        <TabItem title="{prefix}{spanning_sentinel}tail" selected="true" />
      </Tab>
      <List title="{prefix}{spanning_sentinel}list">
        <ListItem title="cat" />
        <ListItem title="cats" />
      </List>
    </Window>
    """.strip()
    harness = _FakeWindowsHarness(xml_sequence=[xml])
    extracted = extract_candidates(xml)
    cat_idx = next(c.idx for c in extracted.candidates if c.title == "cat")
    dm = _FakeDecisionModel(
        [
            DecisionResult(
                noul_answers={},
                choice_answers={"step_action": "EXECUTE", "click_target": str(cat_idx)},
                choice_confidences={"step_action": 0.99, "click_target": 0.99},
                choice_probabilities={},
            )
        ]
    )
    tool = build_decision_subgoal_tool(
        harness_adapter=HarnessToolAdapter(harness, run_id="r-clip-redact", platform="windows"),
        decision_model=dm,
        runtime_secret_values=(spanning_sentinel,),
    )
    raw = await tool.invoke(
        ToolCall(
            name=tool.name,
            arguments={"steps": [{"action": "click", "goal": "top cat suggestion"}]},
            call_id="clip-redact",
        )
    )
    payload = json.loads(raw)
    projected = project_subgoal_completion(payload, (spanning_sentinel,))
    for record in (payload["steps_executed"][0], projected["steps_executed"][0]):
        parent_title = record["sibling_position"]["parent_title"]
        tab_title = record["window_context"]["selected_tab_title"]
        assert "SPANNING" not in parent_title
        assert "SPANNING" not in tab_title
        assert "***" in parent_title
        assert "***" in tab_title
        assert len(parent_title) <= 83
        assert len(tab_title) <= 83
