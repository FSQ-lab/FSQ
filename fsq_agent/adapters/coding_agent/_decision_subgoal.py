# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from fsq_agent.agent_engine import ChoiceQuestion, DecisionModel, DecisionRequest, EngineError, ToolBinding, ToolCall, ToolInputFailure
from fsq_agent.drivers.windows._decision_locator import (
    DEFAULT_MAX_CANDIDATES,
    format_compact_decision_state,
    snapshot_fingerprint,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter

DECISION_SUBGOAL_TOOL_NAME = "run_ui_subgoal"
MAX_STEPS_PER_CALL = 15
MAX_RETRIES_PER_STEP = 2
STEP_ACTION_CONFIDENCE_THRESHOLD = 0.70
TARGET_CONFIDENCE_THRESHOLD = 0.80
STALL_UNCHANGED_LIMIT = 2
DECISION_TIMEOUT_SECONDS = 10.0
WALL_CLOCK_BUDGET_SECONDS = 60.0
SNAPSHOT_RETRY_DELAY_SECONDS = 0.3
SCROLL_WHEEL_DIST = 5
DEFAULT_WAIT_MS = 500
MENU_SETTLE_WAIT_MS = 350
MIN_WAIT_MS = 50
MAX_WAIT_MS = 5000
MAX_DECISION_CALLS_PER_SUBGOAL = 6
_POPUP_CONTROL_TYPES = frozenset({"MenuItem", "ListItem", "TreeItem"})
_VALID_STEP_ACTIONS = frozenset({"click", "type_text", "press_key", "wait"})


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
    cancellation_check: Callable[[], None] | None = None,
    on_decision_event: Callable[[dict[str, Any]], Any] | None = None,
    snapshot_retry_delay_seconds: float = SNAPSHOT_RETRY_DELAY_SECONDS,
    wall_clock_budget_seconds: float = WALL_CLOCK_BUDGET_SECONDS,
) -> ToolBinding:
    """Build the dynamic-only run_ui_subgoal AgentTool for Windows Explore runs."""
    params_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_STEPS_PER_CALL,
                "description": ("Ordered sequence of 1..15 atomic UI steps executed one by one. Each step advances deterministically after the previous step succeeds."),
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["click", "type_text", "press_key", "wait"],
                            "description": "Atomic UI action type for this step.",
                        },
                        "goal": {
                            "type": ["string", "null"],
                            "description": "Required for click and type_text: short description of the single target control.",
                        },
                        "text": {
                            "type": ["string", "null"],
                            "description": "Required for type_text: non-empty literal text to type (never runtimeSecret).",
                        },
                        "key": {
                            "type": ["string", "null"],
                            "description": "Required for press_key: key/shortcut string such as '{ENTER}', '^t', '^l', '{ESC}', '{TAB}'.",
                        },
                        "duration_ms": {
                            "type": ["integer", "null"],
                            "description": "Optional for wait: wait duration in milliseconds (default 500, range 50..5000).",
                        },
                    },
                    "required": ["action", "goal", "text", "key", "duration_ms"],
                    "additionalProperties": False,
                },
            },
            "capture_final_snapshot": {
                "type": ["boolean", "null"],
                "description": (
                    "Optional (default false): set true only when you need a fresh full ui_snapshot XML immediately after all steps succeed. Early blocked/stalled exits always return ui_snapshot."
                ),
            },
        },
        "required": ["steps", "capture_final_snapshot"],
        "additionalProperties": False,
    }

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

    async def invoke(call: ToolCall) -> str:
        args = call.arguments
        if not isinstance(args, dict):
            raise ToolInputFailure("Tool arguments must be a JSON object.")

        parsed_steps, error_hint = _parse_steps(args.get("steps"))
        if parsed_steps is None:
            return _format_result(
                status="unavailable",
                reason="invalid_input",
                steps_executed=[],
                failed_step_index=0,
                ui_snapshot=None,
                model_name=decision_model.model_name,
                decision_calls=0,
                decision_input_tokens=0,
                decision_latency_ms_total=0,
                hint=error_hint or "steps must be a valid array of 1..15 atomic step objects.",
            )

        harness = harness_adapter.harness
        steps_executed: list[dict[str, Any]] = []
        recent_actions: list[dict[str, Any]] = []
        decision_calls = 0
        last_action_name: str | None = None
        decision_input_tokens = 0
        decision_latency_ms_total = 0
        model_name = decision_model.model_name
        current_xml: str | None = None

        def _done(
            status: str,
            reason: str,
            *,
            failed_step_index: int | None,
            xml: str | None,
            hint: str,
        ) -> str:
            return _format_result(
                status=status,
                reason=reason,
                steps_executed=steps_executed,
                failed_step_index=failed_step_index,
                ui_snapshot=xml,
                model_name=model_name,
                decision_calls=decision_calls,
                decision_input_tokens=decision_input_tokens,
                decision_latency_ms_total=decision_latency_ms_total,
                hint=hint,
            )

        def _dispatch(action_name: str, action_params: dict[str, Any]) -> tuple[bool, str | None]:
            try:
                _, step_result = harness_adapter.dispatch_capability_step(action_name, action_params)
            except Exception as exc:
                if getattr(exc, "fsq_evidence_fatal", False):
                    raise EngineError("evidence", "Durable execution evidence failed.") from None
                if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                    raise asyncio.CancelledError() from exc
                return False, str(exc) or type(exc).__name__
            if step_result.status != "passed":
                return False, step_result.error_message or f"{action_name} returned status={step_result.status}"
            return True, None

        capture_final_snapshot = bool(args.get("capture_final_snapshot") is True)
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
            if action_kind == "press_key":
                key_chord = step_spec["key"]
                ok, err = _dispatch("press_key", {"key": key_chord})
                current_xml = None
                step_record = {
                    "step_index": step_idx,
                    "operation": "PRESS_KEY",
                    "action_name": "press_key",
                    "target": key_chord,
                    "status": "passed" if ok else "failed",
                }
                steps_executed.append(step_record)
                recent_actions.append({"step": len(steps_executed), "op": "PRESS_KEY", "target": key_chord, "status": step_record["status"]})
                last_action_name = "press_key"
                if not ok:
                    latest = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    return _done(
                        "blocked",
                        "step_failed",
                        failed_step_index=step_idx,
                        xml=latest,
                        hint=f"Step {step_idx} (press_key {key_chord!r}) failed: {err}. Inspect ui_snapshot and recover.",
                    )
                continue

            if action_kind == "wait":
                duration_ms = step_spec["duration_ms"]
                ok, err = _dispatch("wait_ms", {"duration_ms": duration_ms})
                current_xml = None
                step_record = {
                    "step_index": step_idx,
                    "operation": "WAIT",
                    "action_name": "wait_ms",
                    "target": f"wait {duration_ms}ms",
                    "status": "passed" if ok else "failed",
                }
                steps_executed.append(step_record)
                recent_actions.append({"step": len(steps_executed), "op": "WAIT", "target": f"{duration_ms}ms", "status": step_record["status"]})
                last_action_name = "wait_ms"
                if not ok:
                    latest = await _capture_snapshot_with_retry(harness, snapshot_retry_delay_seconds)
                    return _done(
                        "blocked",
                        "step_failed",
                        failed_step_index=step_idx,
                        xml=latest,
                        hint=f"Step {step_idx} (wait_ms {duration_ms}) failed: {err}.",
                    )
                continue

            # Decision-grounded single-step loop for click / type_text (with up to MAX_RETRIES_PER_STEP scroll/wait retries)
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
                        hint=(
                            f"Decision call budget ({MAX_DECISION_CALLS_PER_SUBGOAL}) reached at step {step_idx} ('{step_goal}'). "
                            "Hand off to the main model: inspect ui_snapshot/screenshot and continue with direct tools."
                        ),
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
                if action_kind == "click":
                    target_choices = {str(c.idx): c.description for c in candidates if c.clickable}
                    target_head_name = "click_target"
                    op_label = "CLICK"
                    exec_desc = f"Click the visible control matching: {step_goal}"
                else:
                    target_choices = {str(c.idx): c.description for c in candidates if c.editable}
                    target_head_name = "type_text_target"
                    op_label = "TYPE_TEXT"
                    exec_desc = f"Type into the visible editable control matching: {step_goal}"

                scroll_locator = _find_scrollable_locator(harness, current_xml, candidates) if attempt < MAX_RETRIES_PER_STEP else None
                step_actions: dict[str, str] = {}
                if target_choices:
                    step_actions["EXECUTE"] = exec_desc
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
                            instructions=f"Decide whether to execute this single UI step now ('{step_goal}'), scroll/wait to reveal the control, or report BLOCKED.",
                            choices=step_actions,
                        )
                    )
                if len(target_choices) >= 2:
                    questions.append(
                        ChoiceQuestion(
                            name=target_head_name,
                            instructions=f"If step_action is EXECUTE, choose the exact control idx for: {step_goal}",
                            choices=target_choices,
                        )
                    )

                compact_state = format_compact_decision_state(
                    subgoal=step_goal,
                    candidates=candidates,
                    recent_actions=recent_actions,
                )

                started = time.perf_counter()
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
                decision_calls += 1
                decision_latency_ms_total += step_latency
                step_tokens = decision.usage.input_tokens if decision.usage is not None else 0
                decision_input_tokens += step_tokens
                if decision.model:
                    model_name = decision.model

                if len(step_actions) == 1:
                    chosen_action = next(iter(step_actions))
                    action_conf = 1.0
                else:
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

                if action_conf < STEP_ACTION_CONFIDENCE_THRESHOLD:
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
                        hint=f"Low step_action confidence ({action_conf:.2f} < {STEP_ACTION_CONFIDENCE_THRESHOLD}) at step {step_idx}. Inspect ui_snapshot.",
                    )

                if chosen_action == "WAIT":
                    ok, err = _dispatch("wait_ms", {"duration_ms": DEFAULT_WAIT_MS})
                    step_record = {
                        "step_index": step_idx,
                        "operation": "WAIT",
                        "action_name": "wait_ms",
                        "target": f"wait {DEFAULT_WAIT_MS}ms",
                        "status": "passed" if ok else "failed",
                    }
                    steps_executed.append(step_record)
                    recent_actions.append({"step": len(steps_executed), "op": "WAIT", "target": f"{DEFAULT_WAIT_MS}ms", "status": step_record["status"]})
                    last_action_name = "wait_ms"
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
                    ok, err = _dispatch("scroll_on", {"locator": scroll_locator, "wheel_dist": wheel_dist})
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
                    last_action_name = "scroll_on"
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

                if action_kind == "click":
                    action_name = "click_on"
                    action_params: dict[str, Any] = {"locator": compiled_locator}
                    target_desc = cand.description
                    if last_action_name == "click_on" and cand.control_type in _POPUP_CONTROL_TYPES:
                        settle_ok, _ = _dispatch("wait_ms", {"duration_ms": MENU_SETTLE_WAIT_MS})
                        settle_rec = {
                            "step_index": step_idx,
                            "operation": "WAIT",
                            "action_name": "wait_ms",
                            "target": f"settle {MENU_SETTLE_WAIT_MS}ms before {cand.control_type}",
                            "status": "passed" if settle_ok else "failed",
                        }
                        steps_executed.append(settle_rec)
                        recent_actions.append({"step": len(steps_executed), "op": "WAIT", "target": f"{MENU_SETTLE_WAIT_MS}ms", "status": settle_rec["status"]})
                        last_action_name = "wait_ms"
                else:
                    action_name = "type_text"
                    action_params = {"locator": compiled_locator, "text": step_spec["text"], "clear": True}
                    target_desc = f"{cand.description} <= {step_spec['text']!r}"

                ok, err = _dispatch(action_name, action_params)
                step_record = {
                    "step_index": step_idx,
                    "operation": op_label,
                    "action_name": action_name,
                    "target": target_desc,
                    "locator": compiled_locator,
                    "status": "passed" if ok else "failed",
                }
                steps_executed.append(step_record)
                recent_actions.append({"step": len(steps_executed), "op": op_label, "target": target_desc, "status": step_record["status"]})
                last_action_name = action_name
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
                current_xml = None
                if not ok:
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
            "Execute an ordered sequence of 2..15 consecutive atomic Windows UI steps (click, type_text, press_key, wait) "
            "using the fast decision model for single-step control grounding. Prefer direct single-step tools for 1-step "
            "actions. Each step runs only after the previous step succeeds and records standard deterministic platform steps."
        ),
        parameters_schema=params_schema,
        invoke=invoke,
        strict=True,
    )


def _parse_steps(raw_steps: object) -> tuple[list[dict[str, Any]] | None, str | None]:
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= MAX_STEPS_PER_CALL):
        return None, f"steps must be a list of 1..{MAX_STEPS_PER_CALL} step objects."
    parsed: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            return None, f"steps[{idx}] must be an object."
        action = item.get("action")
        if not isinstance(action, str) or action not in _VALID_STEP_ACTIONS:
            return None, f"steps[{idx}].action must be one of click, type_text, press_key, wait."
        if action == "click":
            goal = item.get("goal")
            if not isinstance(goal, str) or not goal.strip():
                return None, f"steps[{idx}].goal must be a non-empty string for click."
            parsed.append({"action": "click", "goal": goal.strip()})
        elif action == "type_text":
            goal = item.get("goal")
            text = item.get("text")
            if not isinstance(goal, str) or not goal.strip():
                return None, f"steps[{idx}].goal must be a non-empty string for type_text."
            if not isinstance(text, str) or not text.strip():
                return None, f"steps[{idx}].text must be a non-empty literal string for type_text."
            parsed.append({"action": "type_text", "goal": goal.strip(), "text": text})
        elif action == "press_key":
            key = item.get("key")
            if not isinstance(key, str) or not key.strip():
                return None, f"steps[{idx}].key must be a non-empty string for press_key."
            parsed.append({"action": "press_key", "key": key.strip()})
        else:  # wait
            raw_dur = item.get("duration_ms")
            if raw_dur is None:
                duration_ms = DEFAULT_WAIT_MS
            elif isinstance(raw_dur, bool) or not isinstance(raw_dur, int) or not (MIN_WAIT_MS <= raw_dur <= MAX_WAIT_MS):
                return None, f"steps[{idx}].duration_ms must be an integer between {MIN_WAIT_MS} and {MAX_WAIT_MS}."
            else:
                duration_ms = raw_dur
            parsed.append({"action": "wait", "duration_ms": duration_ms})
    return parsed, None


def _pick_choice(decision: Any, head_name: str, choices: dict[str, str]) -> tuple[str | None, float]:
    if not choices:
        return None, 0.0
    if len(choices) == 1:
        return next(iter(choices)), 1.0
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
