# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fsq_agent.adapters.coding_agent._subgoal_evidence import (
    ABSENCE_LOCATOR_FIELDS,
    DECISION_SUBGOAL_TOOL_NAME,
    STATE_CHECKS,
    STATE_FLAGS,
    absence_match_counts,
    extra_args_evidence,
    extract_sibling_position,
    extract_window_context,
    observation_evidence,
    predicate_evidence,
    sibling_position_evidence,
    window_context_evidence,
)
from fsq_agent.agent_engine import ChoiceQuestion, DecisionModel, DecisionRequest, EngineError, ToolBinding, ToolCall, ToolInputFailure
from fsq_agent.drivers.windows._decision_locator import (
    DEFAULT_MAX_CANDIDATES,
    format_compact_decision_state,
    snapshot_fingerprint,
)
from fsq_agent.models import WindowsAssertNotVisibleParams, WindowsTextAssertion

if TYPE_CHECKING:
    from collections.abc import Callable

    from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter
    from fsq_agent.models import CapabilityExecutionResult, RunnerStepResult

MAX_STEPS_PER_CALL = 30
MAX_RETRIES_PER_STEP = 2
STEP_ACTION_CONFIDENCE_THRESHOLD = 0.45
EXECUTE_ACTION_CONFIDENCE_THRESHOLD = 0.35
TARGET_CONFIDENCE_THRESHOLD = 0.70
STALL_UNCHANGED_LIMIT = 2
DECISION_TIMEOUT_SECONDS = 10.0
WALL_CLOCK_BUDGET_SECONDS = 240.0
SNAPSHOT_RETRY_DELAY_SECONDS = 0.3
SCROLL_WHEEL_DIST = 5
DEFAULT_WAIT_MS = 500
MIN_WAIT_MS = 50
MAX_WAIT_MS = 5000
MAX_DECISION_CALLS_PER_SUBGOAL = 25
_GROUNDED_CAPABILITIES = {
    "click": "click_on",
    "right_click": "right_click_on",
    "hover": "hover_on",
    "type_text": "type_text",
    "assert_visible": "assert_visible",
    "assert_state": "assert_state",
}
_ACTION_INPUTS = {
    "launch_app": {"target", "args", "wait_ms"},
    **{action: {"goal"} for action in _GROUNDED_CAPABILITIES},
    "type_text": {"goal", "text", "clear"},
    "assert_state": {"goal", "state"},
    "assert_not_visible": {"locator"},
    "press_key": {"key", "scope"},
    "wait": {"duration_ms"},
    "kill_app": {"target"},
}
_STEP_FIELDS = {"action"}.union(*_ACTION_INPUTS.values())
_NO_TARGET_MATCH = "NO_MATCH"
_VISIBILITY_ASSERTIONS = {"assert_visible": True, "assert_not_visible": False}
_READ_ONLY_GROUNDED_ACTIONS = frozenset({"assert_visible", "assert_state"})
_RETRYABLE_FAILURE_CATEGORIES = frozenset({"target_resolution_error"})


def _strict_object(properties: dict[str, Any], *, nullable: bool = False) -> dict[str, Any]:
    return {
        "type": ["object", "null"] if nullable else "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def supports_decision_subgoal(
    harness: Any,
    *,
    platform: str,
    enabled: bool,
    decision_model: DecisionModel | None,
) -> bool:
    """Return True when the Windows dynamic Explore runtime can expose run_ui_subgoal."""
    if platform != "windows" or not enabled or decision_model is None:
        return False
    return all(
        callable(getattr(harness, attr, None))
        for attr in (
            "capture_decision_snapshot",
            "extract_decision_candidates",
            "compile_decision_locator",
        )
    )


def build_decision_subgoal_tool(
    *,
    harness_adapter: HarnessToolAdapter,
    decision_model: DecisionModel,
    runtime_secret_values: tuple[str, ...] = (),
    cancellation_check: Callable[[], None] | None = None,
    on_decision_event: Callable[[dict[str, Any]], Any] | None = None,
    on_invoked: Callable[[str], None] | None = None,
    snapshot_retry_delay_seconds: float = SNAPSHOT_RETRY_DELAY_SECONDS,
    wall_clock_budget_seconds: float = WALL_CLOCK_BUDGET_SECONDS,
) -> ToolBinding:
    """Build the dynamic-only run_ui_subgoal AgentTool for Windows Explore runs."""
    params_schema = _strict_object(
        {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_STEPS_PER_CALL,
                "description": f"Ordered sequence of 1..{MAX_STEPS_PER_CALL} Windows steps. Use null for fields that do not apply to a step.",
                "items": _strict_object(
                    {
                        "action": {
                            "type": "string",
                            "enum": list(_ACTION_INPUTS),
                        },
                        "goal": {
                            "type": ["string", "null"],
                            "description": "For click, right_click, hover, type_text, assert_visible, and assert_state: describe the single target control.",
                        },
                        "text": {
                            "type": ["string", "null"],
                            "description": "Required for type_text: non-empty literal text to type (never runtimeSecret).",
                        },
                        "key": {
                            "type": ["string", "null"],
                            "description": "Required for press_key: key/shortcut string such as '{ENTER}', '^t', '^l', '{ESC}', '{TAB}'.",
                        },
                        "scope": {
                            "type": ["string", "null"],
                            "enum": ["window", "desktop", None],
                            "description": "Optional for press_key: 'window' (default) or 'desktop' for system-wide shortcuts.",
                        },
                        "duration_ms": {
                            "type": ["integer", "null"],
                            "description": "Optional for wait: wait duration in milliseconds (default 500, range 50..5000).",
                        },
                        "target": {
                            "type": ["string", "null"],
                            "description": "Descriptive name of the configured app; required for launch_app, optional for kill_app. Does not change the configured target.",
                        },
                        "args": {
                            "type": ["array", "null"],
                            "items": {"type": "string"},
                            "description": "Optional extra arguments for launch_app.",
                        },
                        "wait_ms": {"type": ["integer", "null"], "description": f"Optional wait after launch_app (1..{MAX_WAIT_MS} ms)."},
                        "clear": {"type": ["boolean", "null"], "description": "For type_text, clear before typing (default true)."},
                        "locator": {
                            **_strict_object({field: {"type": ["string", "null"]} for field in ABSENCE_LOCATOR_FIELDS}, nullable=True),
                            "description": "For assert_not_visible: an explicit stable Windows locator. No index or snapshot ref.",
                        },
                        "state": {
                            **_strict_object(
                                {
                                    **{field: {"type": ["boolean", "null"]} for field in STATE_FLAGS},
                                    "text": _strict_object(
                                        {
                                            "contains": {"type": ["string", "null"]},
                                            "equals": {"type": ["string", "null"]},
                                            "attribute": {"type": ["string", "null"], "enum": ["auto", "value", "title", "text", None]},
                                        },
                                        nullable=True,
                                    ),
                                },
                                nullable=True,
                            ),
                            "description": "For assert_state: at least one boolean state check or a text predicate with exactly one of contains/equals.",
                        },
                    },
                ),
            },
            "capture_final_snapshot": {
                "type": ["boolean", "null"],
                "description": (
                    "Optional (default false): set true only when you need a fresh full ui_snapshot XML immediately after all steps succeed. Early blocked/stalled exits always return ui_snapshot."
                ),
            },
        }
    )

    async def _emit(payload: dict[str, Any]) -> None:
        if on_decision_event is None:
            return
        with suppress(Exception):
            res = on_decision_event(payload)
            if asyncio.iscoroutine(res):
                await res

    def _check_cancel() -> None:
        if cancellation_check is None:
            return
        try:
            cancellation_check()
        except Exception as exc:
            if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                raise asyncio.CancelledError() from exc
            raise

    def _invalid_input(message: str, *, failed_step_index: int | None = None, remaining_steps_count: int = 0) -> str:
        return _format_result(
            status="unavailable",
            reason="invalid_input",
            steps_executed=[],
            failed_step_index=failed_step_index,
            remaining_steps_count=remaining_steps_count,
            ui_snapshot=None,
            model_name=decision_model.model_name,
            decision_calls=0,
            decision_input_tokens=0,
            decision_latency_ms_total=0,
            hint=f"{message} No steps ran; correct the input and submit the full queue in one run_ui_subgoal call.",
        )

    async def on_invalid_input(failure: ToolInputFailure) -> str:
        if on_invoked is not None:
            on_invoked(failure.call_id)
        return _invalid_input(failure.message)

    async def invoke(call: ToolCall) -> str:
        if on_invoked is not None:
            on_invoked(call.call_id)
        args = call.arguments
        if not isinstance(args, dict):
            return _invalid_input("Tool arguments must be a JSON object.")
        if args.keys() - params_schema["properties"].keys():
            return _invalid_input("Only steps and capture_final_snapshot are accepted.")
        capture_final_snapshot = args.get("capture_final_snapshot")
        if capture_final_snapshot is not None and not isinstance(capture_final_snapshot, bool):
            return _invalid_input("capture_final_snapshot must be a boolean or null.")

        raw_steps = args.get("steps")
        if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_STEPS_PER_CALL:
            return _invalid_input(f"Supply a queue of 1..{MAX_STEPS_PER_CALL} step objects.")
        parsed_steps: list[dict[str, Any]] = []
        for idx, raw_step in enumerate(raw_steps):
            try:
                parsed_steps.append(_parse_step(raw_step))
            except (TypeError, ValueError) as exc:
                return _invalid_input(
                    f"steps[{idx}]: {exc}.",
                    failed_step_index=idx,
                    remaining_steps_count=len(raw_steps) - idx - 1,
                )

        harness = harness_adapter.harness
        steps_executed: list[dict[str, Any]] = []
        recent_actions: list[dict[str, Any]] = []
        decision_calls = 0
        decision_input_tokens = 0
        decision_latency_ms_total = 0
        model_name = decision_model.model_name
        current_xml: str | None = None
        latest_xml: str | None = None

        def _done(
            status: str,
            reason: str,
            *,
            failed_step_index: int | None,
            xml: str | None,
            hint: str,
        ) -> str:
            remaining = 0
            if failed_step_index is not None:
                remaining = len(parsed_steps) - failed_step_index - 1
                hint += (
                    " Inspect and recover only the failed step; do not repeat completed actions or mutations with uncertain effects."
                    " If steps remain, submit all steps after the failed step in one run_ui_subgoal call."
                )
            return _format_result(
                status=status,
                reason=reason,
                steps_executed=steps_executed,
                failed_step_index=failed_step_index,
                remaining_steps_count=remaining,
                ui_snapshot=xml if status == "done" else xml or latest_xml,
                model_name=model_name,
                decision_calls=decision_calls,
                decision_input_tokens=decision_input_tokens,
                decision_latency_ms_total=decision_latency_ms_total,
                hint=hint,
            )

        def _dispatch(action_name: str, action_params: dict[str, Any]) -> tuple[bool, str | None, RunnerStepResult | None, CapabilityExecutionResult | None]:
            try:
                step_result, capability_result = harness_adapter.dispatch_capability_step(action_name, action_params)
            except Exception as exc:
                if getattr(exc, "fsq_evidence_fatal", False):
                    raise EngineError("evidence", "Durable execution evidence failed.") from None
                if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                    raise asyncio.CancelledError() from exc
                return False, str(exc) or type(exc).__name__, None, None
            if step_result.status != "passed":
                return False, step_result.error_message or f"{action_name} returned status={step_result.status}", step_result, capability_result
            return True, None, step_result, capability_result

        def _record_dispatch(
            step_idx: int,
            action_name: str,
            operation: str,
            params: dict[str, Any],
            target: str,
            *,
            sibling_position: dict[str, Any] | None = None,
            window_context: dict[str, Any] | None = None,
        ) -> tuple[bool, str | None, str | None]:
            ok, err, step_result, capability_result = _dispatch(action_name, params)
            status = "passed" if ok else "failed"
            failure_category = step_result.failure_category if step_result is not None else None
            assertion = _assertion_evidence(action_name, params, step_result, capability_result, runtime_secret_values)
            if assertion and step_result is not None:
                status = step_result.status
                if failure_category is not None:
                    assertion["failure_category"] = failure_category
            extra_evidence: dict[str, Any] = {}
            if sibling_position:
                projected_pos = sibling_position_evidence(sibling_position, runtime_secret_values)
                if projected_pos:
                    extra_evidence["sibling_position"] = projected_pos
            if window_context:
                projected_ctx = window_context_evidence(window_context, runtime_secret_values)
                if projected_ctx:
                    extra_evidence["window_context"] = projected_ctx
            if action_name == "launch_app" and isinstance(params.get("extra_args"), list):
                projected_args = extra_args_evidence(params["extra_args"], runtime_secret_values)
                if projected_args:
                    extra_evidence["extra_args"] = projected_args
            steps_executed.append(
                {
                    "step_index": step_idx,
                    "operation": operation,
                    "action_name": action_name,
                    "target": target,
                    "status": status,
                    **({"locator": params["locator"]} if "locator" in params else {}),
                    **assertion,
                    **extra_evidence,
                }
            )
            recent_actions.append({"step": len(steps_executed), "op": operation, "target": target, "status": status})
            return ok, err, failure_category

        invocation_started = time.perf_counter()

        def _budget_exceeded() -> bool:
            return wall_clock_budget_seconds >= 0 and (time.perf_counter() - invocation_started) >= wall_clock_budget_seconds

        for step_idx, step_spec in enumerate(parsed_steps):
            _check_cancel()
            if _budget_exceeded():
                latest = current_xml if current_xml is not None else await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                return _done(
                    "blocked",
                    "time_budget_exceeded",
                    failed_step_index=step_idx,
                    xml=latest,
                    hint=f"Wall-clock budget ({wall_clock_budget_seconds:.0f}s) exceeded before step {step_idx}. Inspect ui_snapshot and continue.",
                )
            action_kind = step_spec["action"]
            if action_kind not in _GROUNDED_CAPABILITIES:
                action_name = "wait_ms" if action_kind == "wait" else action_kind
                ok, err, _ = _record_dispatch(step_idx, action_name, action_kind.upper(), step_spec["params"], step_spec["target"])
                current_xml = None
                if not ok:
                    latest = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    return _done(
                        "blocked",
                        "step_failed",
                        failed_step_index=step_idx,
                        xml=latest,
                        hint=f"Step {step_idx} ({action_name}) failed: {err}.",
                    )
                if action_kind == "launch_app" and (launch_wait := step_spec["wait_ms"]) is not None:
                    _check_cancel()
                    if _budget_exceeded():
                        return _done(
                            "blocked",
                            "time_budget_exceeded",
                            failed_step_index=step_idx,
                            xml=await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds),
                            hint=f"Launch passed but the time budget expired before its {launch_wait} ms wait; do not relaunch.",
                        )
                    ok, err, _ = _record_dispatch(step_idx, "wait_ms", "WAIT", {"duration_ms": launch_wait}, f"wait {launch_wait}ms")
                    if not ok:
                        return _done(
                            "blocked",
                            "step_failed",
                            failed_step_index=step_idx,
                            xml=await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds),
                            hint=f"Launch passed but the post-launch wait failed: {err}. Recover the wait only; do not relaunch.",
                        )
                continue

            step_goal = step_spec["goal"]
            unchanged_streak = 0
            last_fingerprint: str | None = None
            step_completed = False

            for attempt in range(MAX_RETRIES_PER_STEP + 1):
                _check_cancel()
                if _budget_exceeded():
                    latest = current_xml if current_xml is not None else await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    return _done(
                        "blocked",
                        "time_budget_exceeded",
                        failed_step_index=step_idx,
                        xml=latest,
                        hint=f"Wall-clock budget ({wall_clock_budget_seconds:.0f}s) exceeded at step {step_idx}. Inspect ui_snapshot and continue.",
                    )
                if decision_calls >= MAX_DECISION_CALLS_PER_SUBGOAL:
                    latest = current_xml if current_xml is not None else await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    return _done(
                        "blocked",
                        "decision_budget_exceeded",
                        failed_step_index=step_idx,
                        xml=latest,
                        hint=(f"Decision call budget ({MAX_DECISION_CALLS_PER_SUBGOAL}) reached at step {step_idx} ('{step_goal}'). Use the snapshot or screenshot to recover this step."),
                    )
                if current_xml is None:
                    current_xml = await _peek_or_capture_snapshot(harness, snapshot_retry_delay_seconds)
                if not isinstance(current_xml, str) or not current_xml.strip():
                    return _done(
                        "unavailable",
                        "snapshot_unavailable",
                        failed_step_index=step_idx,
                        xml=None,
                        hint=f"Failed to capture Windows ui_snapshot at step {step_idx}. Verify the target window is active.",
                    )
                latest_xml = current_xml

                extraction = _safe_extract_candidates(harness, current_xml)
                if extraction is None:
                    return _done(
                        "unavailable",
                        "snapshot_unavailable",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Windows ui_snapshot could not be parsed at step {step_idx}. Inspect ui_snapshot directly.",
                    )
                if extraction.too_many_candidates:
                    return _done(
                        "unavailable",
                        "too_many_candidates",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Window has {extraction.total_found} candidates (hard limit exceeded) at step {step_idx}. Use explicit locators.",
                    )

                candidates = extraction.candidates
                fingerprint = snapshot_fingerprint(candidates)
                candidates_by_key = {str(c.idx): c for c in candidates}
                target_head_name = f"{action_kind}_target"
                op_label = action_kind.upper()
                if action_kind == "click":
                    target_choices = {str(c.idx): c.description for c in candidates if c.clickable}
                elif action_kind == "type_text":
                    target_choices = {str(c.idx): c.description for c in candidates if c.editable}
                else:
                    target_choices = {str(c.idx): c.description for c in candidates}

                scroll_locator = _find_scrollable_locator(harness, current_xml, candidates) if attempt < MAX_RETRIES_PER_STEP else None
                step_actions: dict[str, str] = {}
                if target_choices:
                    step_actions["EXECUTE"] = f"Perform {action_kind} now on the visible candidate matching: {step_goal}"
                if scroll_locator is not None:
                    step_actions["SCROLL_DOWN"] = "Target control is not visible yet; scroll down to reveal it."
                    step_actions["SCROLL_UP"] = "Target control is not visible yet; scroll up to reveal it."
                if attempt < MAX_RETRIES_PER_STEP:
                    step_actions["WAIT"] = "Target control is still loading; wait briefly before retrying."
                step_actions["BLOCKED"] = "Target control is missing or blocked by an unexpected dialog/state."

                questions: list[ChoiceQuestion] = []
                if len(step_actions) >= 2:
                    questions.append(
                        ChoiceQuestion(
                            name="step_action",
                            instructions=(
                                f"For this single UI step ('{step_goal}'), prefer EXECUTE whenever a matching target control is visible "
                                "in the candidates. Only choose SCROLL, WAIT, or BLOCKED when no matching control is visible."
                            ),
                            choices=step_actions,
                        )
                    )
                if target_choices:
                    head_choices = target_choices
                    if len(target_choices) == 1:
                        head_choices = {**target_choices, _NO_TARGET_MATCH: "The candidate does not match the requested control."}
                    questions.append(
                        ChoiceQuestion(
                            name=target_head_name,
                            instructions=f"If step_action is EXECUTE, choose the exact control idx for: {step_goal}",
                            choices=head_choices,
                        )
                    )
                if not questions:
                    return _done(
                        "blocked",
                        "step_retries_exhausted",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"No eligible target candidates or retries remain at step {step_idx}.",
                    )

                compact_state = format_compact_decision_state(
                    subgoal=step_goal,
                    candidates=candidates,
                    recent_actions=recent_actions,
                )

                started = time.perf_counter()
                decision_calls += 1
                try:
                    decision = await asyncio.wait_for(
                        decision_model.decide(
                            DecisionRequest(
                                state=compact_state,
                                questions=tuple(questions),
                                timeout_seconds=DECISION_TIMEOUT_SECONDS,
                            )
                        ),
                        timeout=DECISION_TIMEOUT_SECONDS + 1.0,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - decision failures degrade safely to main LLM.
                    step_latency = int((time.perf_counter() - started) * 1000)
                    decision_latency_ms_total += step_latency
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": op_label,
                            "confidence": None,
                            "target_confidence": None,
                            "status": "unavailable",
                            "reason": "decision_unavailable",
                            "input_tokens": 0,
                        }
                    )
                    return _done(
                        "unavailable",
                        "decision_unavailable",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Decision model unavailable at step {step_idx} ({type(exc).__name__}). Use ui_snapshot directly.",
                    )

                step_latency = int((time.perf_counter() - started) * 1000)
                decision_latency_ms_total += step_latency
                step_tokens = decision.usage.input_tokens if decision.usage is not None else 0
                decision_input_tokens += step_tokens
                if decision.model:
                    model_name = decision.model

                chosen_action = decision.choice_answers.get("step_action", "")
                action_conf = float(decision.choice_confidences.get("step_action", 0.0))

                if chosen_action == "BLOCKED" or chosen_action not in step_actions:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": "BLOCKED",
                            "confidence": round(action_conf, 4),
                            "target_confidence": None,
                            "status": "blocked",
                            "reason": "model_blocked",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "model_blocked",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Decision model reported BLOCKED at step {step_idx} ('{step_goal}'). Inspect ui_snapshot and handle directly.",
                    )

                action_threshold = EXECUTE_ACTION_CONFIDENCE_THRESHOLD if chosen_action == "EXECUTE" else STEP_ACTION_CONFIDENCE_THRESHOLD
                if action_conf < action_threshold:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": op_label if chosen_action == "EXECUTE" else chosen_action,
                            "confidence": round(action_conf, 4),
                            "target_confidence": None,
                            "status": "blocked",
                            "reason": "low_confidence",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "low_confidence",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Low step_action confidence ({action_conf:.2f} < {action_threshold}) at step {step_idx}. Inspect ui_snapshot.",
                    )

                if chosen_action == "WAIT":
                    ok, err, _, _ = _dispatch("wait_ms", {"duration_ms": DEFAULT_WAIT_MS})
                    step_record = {
                        "step_index": step_idx,
                        "operation": "WAIT",
                        "action_name": "wait_ms",
                        "target": f"wait {DEFAULT_WAIT_MS}ms",
                        "status": "passed" if ok else "failed",
                    }
                    steps_executed.append(step_record)
                    recent_actions.append({"step": len(steps_executed), "op": "WAIT", "target": f"{DEFAULT_WAIT_MS}ms", "status": step_record["status"]})
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": "WAIT",
                            "confidence": round(action_conf, 4),
                            "target_confidence": None,
                            "status": "passed" if ok else "failed",
                            "reason": "step_retry_wait" if ok else "step_failed",
                            "input_tokens": step_tokens,
                        }
                    )
                    if not ok:
                        latest = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                        return _done(
                            "blocked",
                            "step_failed",
                            failed_step_index=step_idx,
                            xml=latest,
                            hint=f"Retry wait_ms failed at step {step_idx}: {err}.",
                        )
                    current_xml = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    last_fingerprint = fingerprint
                    continue

                if chosen_action in {"SCROLL_DOWN", "SCROLL_UP"}:
                    assert scroll_locator is not None  # noqa: S101 - only offered when scroll_locator exists
                    wheel_dist = -SCROLL_WHEEL_DIST if chosen_action == "SCROLL_DOWN" else SCROLL_WHEEL_DIST
                    ok, err, _, _ = _dispatch("scroll_on", {"locator": scroll_locator, "wheel_dist": wheel_dist})
                    step_record = {
                        "step_index": step_idx,
                        "operation": chosen_action,
                        "action_name": "scroll_on",
                        "target": f"scroll {wheel_dist}",
                        "locator": scroll_locator,
                        "status": "passed" if ok else "failed",
                    }
                    steps_executed.append(step_record)
                    recent_actions.append({"step": len(steps_executed), "op": chosen_action, "target": f"scroll {wheel_dist}", "status": step_record["status"]})
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": chosen_action,
                            "confidence": round(action_conf, 4),
                            "target_confidence": None,
                            "status": "passed" if ok else "failed",
                            "reason": "step_retry_scroll" if ok else "step_failed",
                            "input_tokens": step_tokens,
                        }
                    )
                    if not ok:
                        latest = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                        return _done(
                            "blocked",
                            "step_failed",
                            failed_step_index=step_idx,
                            xml=latest,
                            hint=f"Retry scroll_on failed at step {step_idx}: {err}.",
                        )
                    next_xml = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    if not isinstance(next_xml, str) or not next_xml.strip():
                        return _done(
                            "unavailable",
                            "snapshot_unavailable",
                            failed_step_index=step_idx,
                            xml=current_xml,
                            hint=f"Failed to capture post-scroll ui_snapshot at step {step_idx}.",
                        )
                    next_ext = _safe_extract_candidates(harness, next_xml)
                    if next_ext is not None and not next_ext.too_many_candidates:
                        next_fp = snapshot_fingerprint(next_ext.candidates)
                        if next_fp == fingerprint or (last_fingerprint is not None and next_fp == last_fingerprint):
                            unchanged_streak += 1
                        else:
                            unchanged_streak = 0
                        last_fingerprint = next_fp
                        if unchanged_streak >= STALL_UNCHANGED_LIMIT:
                            return _done(
                                "stalled",
                                "unchanged_fingerprint",
                                failed_step_index=step_idx,
                                xml=next_xml,
                                hint=f"UI unchanged after {unchanged_streak} consecutive scrolls at step {step_idx}. Inspect ui_snapshot.",
                            )
                    current_xml = next_xml
                    continue

                # EXECUTE
                chosen_key, target_conf = _pick_choice(decision, target_head_name, target_choices)
                if chosen_key is None or target_conf < TARGET_CONFIDENCE_THRESHOLD:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": op_label,
                            "confidence": round(action_conf, 4),
                            "target_confidence": round(target_conf, 4) if target_conf is not None else None,
                            "status": "blocked",
                            "reason": "low_confidence",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "low_confidence",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Low {target_head_name} confidence at step {step_idx} ('{step_goal}'). Inspect ui_snapshot.",
                    )

                cand = candidates_by_key[chosen_key]
                compiled_locator = harness.compile_decision_locator(current_xml, cand.idx)
                if not isinstance(compiled_locator, dict) or not compiled_locator:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": op_label,
                            "confidence": round(action_conf, 4),
                            "target_confidence": round(target_conf, 4),
                            "status": "blocked",
                            "reason": "locator_compile_failed",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "locator_compile_failed",
                        failed_step_index=step_idx,
                        xml=current_xml,
                        hint=f"Could not compile unique stable locator at step {step_idx}. Use ui_snapshot directly.",
                    )

                action_name = _GROUNDED_CAPABILITIES[action_kind]
                action_params = {"locator": compiled_locator, **step_spec["params"]}
                sibling_pos = extract_sibling_position(current_xml, cand.idx)
                window_ctx = extract_window_context(current_xml)
                ok, err, failure_category = _record_dispatch(
                    step_idx,
                    action_name,
                    op_label,
                    action_params,
                    cand.description,
                    sibling_position=sibling_pos,
                    window_context=window_ctx,
                )
                await _emit(
                    {
                        "decision_model": model_name,
                        "decision_latency_ms": step_latency,
                        "operation": op_label,
                        "confidence": round(action_conf, 4),
                        "target_confidence": round(target_conf, 4),
                        "status": "passed" if ok else "failed",
                        "reason": "step_executed" if ok else "step_failed",
                        "input_tokens": step_tokens,
                    }
                )
                if not ok or action_kind not in _READ_ONLY_GROUNDED_ACTIONS:
                    current_xml = None
                if not ok:
                    if attempt < MAX_RETRIES_PER_STEP and failure_category in _RETRYABLE_FAILURE_CATEGORIES:
                        if snapshot_retry_delay_seconds > 0:
                            await asyncio.sleep(snapshot_retry_delay_seconds)
                        current_xml = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                        continue
                    latest = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    return _done(
                        "blocked",
                        "step_failed",
                        failed_step_index=step_idx,
                        xml=latest,
                        hint=f"Step {step_idx} ({action_name}) failed: {err}. Inspect ui_snapshot and recover.",
                    )
                step_completed = True
                break

            if not step_completed:
                return _done(
                    "blocked",
                    "step_retries_exhausted",
                    failed_step_index=step_idx,
                    xml=current_xml,
                    hint=f"Step {step_idx} ('{step_goal}') did not find target after {MAX_RETRIES_PER_STEP} retries. Inspect ui_snapshot.",
                )

        # All ordered steps completed — skip redundant terminal UIA snapshot unless caller requested it.
        final_xml: str | None = None
        if capture_final_snapshot:
            final_xml = current_xml if current_xml is not None else await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
        return _done(
            "done",
            "subgoal_completed",
            failed_step_index=None,
            xml=final_xml,
            hint=(
                "All steps completed. Use the returned ui_snapshot for deterministic assertions or next actions."
                if capture_final_snapshot
                else "All steps completed. Proceed with assertions or next steps (call ui_snapshot if fresh XML is needed)."
            ),
        )

    return ToolBinding(
        name=DECISION_SUBGOAL_TOOL_NAME,
        description=(
            f"Execute an entire ordered Windows case of 1..{MAX_STEPS_PER_CALL} supported steps in one call, from launch through "
            "interactions, deterministic assertions, and teardown. Only the active step is grounded. Each successful step records "
            "standard deterministic capabilities; on early stop, recover the failed step and resume the remaining queue."
        ),
        parameters_schema=params_schema,
        invoke=invoke,
        on_invalid_input=on_invalid_input,
        strict=True,
    )


def _assertion_evidence(action: str, params: dict[str, Any], step_result: RunnerStepResult | None, capability: CapabilityExecutionResult | None, secrets: tuple[str, ...]) -> dict[str, Any]:
    if action == "assert_state":
        predicate = predicate_evidence(params, secrets)
    elif action in _VISIBILITY_ASSERTIONS:
        predicate = {"visible": _VISIBILITY_ASSERTIONS[action]}
    else:
        return {}
    # Status alone cannot establish a visibility fact: the Harness boundary does
    # not attest which implementation produced an outputless verdict.
    observed = {}
    if capability is not None and not capability.sensitivity:
        observed = observation_evidence(capability.output, secrets)
        if action == "assert_not_visible" and step_result is not None:
            invoke = next((phase for phase in step_result.phase_reports if phase.phase == "invoke"), None)
            if invoke is not None:
                observed.update(absence_match_counts(invoke.metadata.get("harness_metadata")))
    if action == "assert_not_visible":
        locator = params.get("locator")
        if isinstance(locator, dict) and any(key.startswith("parent_") and locator.get(key) is not None for key in locator):
            observed["search_scope"] = "descendants"
    return {"predicate": predicate, **({"observed": observed} if observed else {})}


def _parse_step(item: object) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise TypeError("step must be an object")
    if item.keys() - _STEP_FIELDS:
        raise ValueError("step contains fields not declared in the tool schema")
    action = item.get("action")
    if not isinstance(action, str) or action not in _ACTION_INPUTS:
        raise ValueError(f"action must be one of {', '.join(_ACTION_INPUTS)}")
    inapplicable = sorted(field for field, value in item.items() if field != "action" and value is not None and field not in _ACTION_INPUTS[action])
    if inapplicable:
        raise ValueError(f"fields not applicable to {action}: {', '.join(inapplicable)}")
    params: dict[str, Any] = {}
    if action in _GROUNDED_CAPABILITIES:
        goal = _nonempty_string(item.get("goal"), "goal")
        if action == "type_text":
            text = item.get("text")
            _nonempty_string(text, "literal text")
            clear = item.get("clear")
            if clear is not None and not isinstance(clear, bool):
                raise ValueError("clear must be a boolean or null")
            params = {"text": text, "clear": True if clear is None else clear}
        elif action == "assert_state":
            params = _parse_assertion_state(item.get("state"))
        return {"action": action, "goal": goal, "params": params}
    if action == "press_key":
        key = _nonempty_string(item.get("key"), "key")
        scope = item.get("scope")
        if scope is not None and scope not in {"window", "desktop"}:
            raise ValueError("scope must be 'window', 'desktop', or null")
        params = {"key": key}
        if scope is not None:
            params["scope"] = scope
        return {"action": action, "target": key, "params": params}
    if action == "wait":
        duration = item.get("duration_ms")
        if duration is None:
            duration = DEFAULT_WAIT_MS
        if type(duration) is not int or not MIN_WAIT_MS <= duration <= MAX_WAIT_MS:
            raise ValueError(f"duration_ms must be an integer between {MIN_WAIT_MS} and {MAX_WAIT_MS}")
        return {"action": action, "target": f"wait {duration}ms", "params": {"duration_ms": duration}}
    if action == "assert_not_visible":
        locator = item.get("locator")
        if not isinstance(locator, dict) or locator.keys() - ABSENCE_LOCATOR_FIELDS:
            raise ValueError("assert_not_visible requires a Windows locator without index or undeclared fields")
        assertion = WindowsAssertNotVisibleParams.model_validate({"locator": locator}, strict=True)
        return {"action": action, "target": "absent control", "params": assertion.model_dump(exclude_none=True)}

    target = item.get("target")
    if action == "kill_app":
        return {"action": action, "target": "configured app" if target is None else _nonempty_string(target, "target"), "params": {}}
    target = _nonempty_string(target, "target")
    launch_args = item.get("args")
    if launch_args is not None:
        if not isinstance(launch_args, list) or any(not isinstance(arg, str) for arg in launch_args):
            raise ValueError("args must be a list of strings or null")
        params["extra_args"] = launch_args
    wait_ms = item.get("wait_ms")
    if wait_ms is not None and (type(wait_ms) is not int or not 1 <= wait_ms <= MAX_WAIT_MS):
        raise ValueError(f"wait_ms must be an integer between 1 and {MAX_WAIT_MS}")
    return {"action": action, "target": target, "params": params, "wait_ms": wait_ms}


def _nonempty_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _parse_assertion_state(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.keys() - {*STATE_FLAGS, "text"}:
        raise ValueError("state must use only text, enabled, visible, focused, selected, checked, or optional")
    state: dict[str, Any] = {}
    for field in STATE_FLAGS:
        value = raw.get(field)
        if value is not None:
            if not isinstance(value, bool):
                raise ValueError(f"state.{field} must be a boolean or null")
            state[field] = value
    text = raw.get("text")
    if text is not None:
        if isinstance(text, dict) and "attribute" in text and text["attribute"] is None:
            text = {key: value for key, value in text.items() if key != "attribute"}
        state["text"] = WindowsTextAssertion.model_validate(text, strict=True).model_dump(exclude_none=True, exclude_unset=True)
    elif not any(field in state for field in STATE_CHECKS):
        raise ValueError("state requires a text predicate or at least one boolean state check")
    return state


def _pick_choice(decision: Any, head_name: str, choices: dict[str, str]) -> tuple[str | None, float]:
    chosen = decision.choice_answers.get(head_name)
    if chosen not in choices:
        return None, 0.0
    return chosen, float(decision.choice_confidences.get(head_name, 0.0))


async def _peek_or_capture_snapshot(harness: Any, retry_delay_seconds: float) -> str | None:
    peek = getattr(harness, "peek_cached_decision_snapshot", None)
    if callable(peek):
        with suppress(Exception):
            cached = peek()
            if isinstance(cached, str) and cached.strip():
                return cached
    return await _capture_snapshot_with_retry(harness, retry_delay_seconds)


async def _capture_snapshot_with_retry(harness: Any, retry_delay_seconds: float) -> str | None:
    for attempt in range(2):
        xml = _safe_capture_snapshot(harness)
        if xml is not None:
            return xml
        if attempt == 0 and retry_delay_seconds > 0:
            await asyncio.sleep(retry_delay_seconds)
    return None


def _safe_capture_snapshot(harness: Any) -> str | None:
    try:
        xml = harness.capture_decision_snapshot()
    except Exception:  # noqa: BLE001 - snapshot capture failures degrade safely.
        return None
    return xml if isinstance(xml, str) and xml.strip() else None


def _safe_extract_candidates(harness: Any, xml: str) -> Any | None:
    try:
        return harness.extract_decision_candidates(xml, max_candidates=DEFAULT_MAX_CANDIDATES)
    except Exception:  # noqa: BLE001 - XML parsing failures degrade safely.
        return None


def _find_scrollable_locator(harness: Any, xml: str, candidates: Any) -> dict[str, Any] | None:
    for cand in candidates:
        if not getattr(cand, "scrollable", False):
            continue
        loc = harness.compile_decision_locator(xml, cand.idx)
        if isinstance(loc, dict) and loc:
            return loc
    return None


def _format_result(
    *,
    status: str,
    reason: str,
    steps_executed: list[dict[str, Any]],
    failed_step_index: int | None,
    remaining_steps_count: int,
    ui_snapshot: str | None,
    model_name: str,
    decision_calls: int,
    decision_input_tokens: int,
    decision_latency_ms_total: int,
    hint: str,
) -> str:
    return json.dumps(
        {
            "status": status,
            "reason": reason,
            "failed_step_index": failed_step_index,
            "remaining_steps_count": remaining_steps_count,
            "steps_executed": steps_executed,
            "ui_snapshot": ui_snapshot,
            "metrics": {
                "decision_model": model_name,
                "decision_calls": decision_calls,
                "decision_input_tokens": decision_input_tokens,
                "decision_latency_ms_total": decision_latency_ms_total,
            },
            "hint": hint,
        },
        ensure_ascii=False,
    )
