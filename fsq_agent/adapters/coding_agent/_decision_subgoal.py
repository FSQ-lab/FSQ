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
    from collections.abc import Awaitable, Callable

    from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter

DECISION_SUBGOAL_TOOL_NAME = "run_ui_subgoal"
DEFAULT_MAX_STEPS = 10
MAX_ALLOWED_STEPS = 15
OPERATION_CONFIDENCE_THRESHOLD = 0.70
TARGET_CONFIDENCE_THRESHOLD = 0.80
INTERACTIVE_SPLIT_OPERATIONS = frozenset({"CLICK", "TYPE_TEXT", "PRESS_KEY"})
SPLIT_VOTE_OPERATION_MIN_CONFIDENCE = 0.45
SPLIT_VOTE_TOP2_COMBINED_THRESHOLD = 0.75
SPLIT_VOTE_TERMINAL_MAX_PROBABILITY = 0.25
SPLIT_VOTE_TARGET_CONFIDENCE_THRESHOLD = 0.85
STALL_UNCHANGED_LIMIT = 2
DECISION_TIMEOUT_SECONDS = 10.0
DEFAULT_KEYS: tuple[str, ...] = ("{ENTER}", "{ESC}", "{TAB}")
SCROLL_WHEEL_DIST = 5
WAIT_STEP_MS = 500


def supports_decision_subgoal(
    harness: Any,
    *,
    platform: str,
    enabled: bool,
    decision_model: DecisionModel | None,
) -> bool:
    if platform != "windows" or not enabled or decision_model is None:
        return False
    return all(callable(getattr(harness, attr, None)) for attr in ("capture_decision_snapshot", "extract_decision_candidates", "compile_decision_locator"))


def build_decision_subgoal_tool(
    *,
    harness_adapter: HarnessToolAdapter,
    decision_model: DecisionModel,
    cancellation_check: Callable[[], None] | None = None,
    on_decision_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
) -> ToolBinding:
    parameters_schema: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["subgoal", "text_inputs", "keys", "max_steps"],
        "properties": {
            "subgoal": {
                "type": "string",
                "description": (
                    "Concise description of the consecutive Windows UI interaction sequence to execute "
                    "(for example, 'Click Settings and more, select Settings, open New Tab, type edge://settings in the address bar and press Enter')."
                ),
            },
            "text_inputs": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": (
                    "Optional list of exact literal text strings to type during this subgoal (for example, ['edge://settings']). "
                    "Pass null if no typing is needed. Do not pass runtimeSecret credentials here; call type_text directly for secrets."
                ),
            },
            "keys": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": ("Optional extra Windows key chords (for example, ['^t']) merged with defaults ['{ENTER}', '{ESC}', '{TAB}']. Pass null to use the defaults."),
            },
            "max_steps": {
                "type": ["integer", "null"],
                "minimum": 1,
                "maximum": MAX_ALLOWED_STEPS,
                "description": f"Optional maximum UI actions to run before returning (default {DEFAULT_MAX_STEPS}, range 1..{MAX_ALLOWED_STEPS}). Pass null for default.",
            },
        },
    }

    async def _emit(metrics: dict[str, Any]) -> None:
        if on_decision_event is None:
            return
        outcome = on_decision_event(metrics)
        if outcome is not None:
            await outcome

    async def _invalid_input(failure: ToolInputFailure) -> str:
        return json.dumps(
            {
                "tool_name": DECISION_SUBGOAL_TOOL_NAME,
                "status": "unavailable",
                "reason": "invalid_input",
                "steps_executed": [],
                "ui_snapshot": None,
                "metrics": {
                    "decision_model": decision_model.model_name,
                    "decision_calls": 0,
                    "decision_input_tokens": 0,
                    "decision_latency_ms_total": 0,
                },
                "hint": failure.message,
            },
            ensure_ascii=False,
        )

    async def invoke(call: ToolCall) -> str:
        harness = harness_adapter.harness
        args = call.arguments or {}

        raw_subgoal = args.get("subgoal")
        if not isinstance(raw_subgoal, str) or not raw_subgoal.strip():
            return _format_result(
                status="unavailable",
                reason="invalid_input",
                steps_executed=[],
                ui_snapshot=None,
                model_name=decision_model.model_name,
                decision_calls=0,
                decision_input_tokens=0,
                decision_latency_ms_total=0,
                hint="subgoal must be a non-empty string.",
            )
        subgoal = raw_subgoal.strip()

        raw_text_inputs = args.get("text_inputs")
        text_inputs: list[str] = []
        if raw_text_inputs is not None:
            if not isinstance(raw_text_inputs, list) or any(not isinstance(item, str) or not item.strip() for item in raw_text_inputs):
                return _format_result(
                    status="unavailable",
                    reason="invalid_input",
                    steps_executed=[],
                    ui_snapshot=None,
                    model_name=decision_model.model_name,
                    decision_calls=0,
                    decision_input_tokens=0,
                    decision_latency_ms_total=0,
                    hint="text_inputs must be null or a list of non-empty strings.",
                )
            text_inputs = list(raw_text_inputs)

        raw_keys = args.get("keys")
        merged_keys: list[str] = list(DEFAULT_KEYS)
        if raw_keys is not None:
            if not isinstance(raw_keys, list) or any(not isinstance(item, str) or not item.strip() for item in raw_keys):
                return _format_result(
                    status="unavailable",
                    reason="invalid_input",
                    steps_executed=[],
                    ui_snapshot=None,
                    model_name=decision_model.model_name,
                    decision_calls=0,
                    decision_input_tokens=0,
                    decision_latency_ms_total=0,
                    hint="keys must be null or a list of non-empty Windows key strings.",
                )
            for key in raw_keys:
                stripped = key.strip()
                if stripped not in merged_keys:
                    merged_keys.append(stripped)

        raw_max_steps = args.get("max_steps")
        if raw_max_steps is None:
            max_steps = DEFAULT_MAX_STEPS
        elif isinstance(raw_max_steps, int) and not isinstance(raw_max_steps, bool) and 1 <= raw_max_steps <= MAX_ALLOWED_STEPS:
            max_steps = raw_max_steps
        else:
            return _format_result(
                status="unavailable",
                reason="invalid_input",
                steps_executed=[],
                ui_snapshot=None,
                model_name=decision_model.model_name,
                decision_calls=0,
                decision_input_tokens=0,
                decision_latency_ms_total=0,
                hint=f"max_steps must be an integer between 1 and {MAX_ALLOWED_STEPS} or null.",
            )

        steps_executed: list[dict[str, Any]] = []
        recent_actions: list[dict[str, Any]] = []
        decision_calls = 0
        decision_input_tokens = 0
        decision_latency_ms_total = 0
        model_name = decision_model.model_name

        def _done(status: str, reason: str, *, xml: str | None, hint: str) -> str:
            return _format_result(
                status=status,
                reason=reason,
                steps_executed=steps_executed,
                ui_snapshot=xml,
                model_name=model_name,
                decision_calls=decision_calls,
                decision_input_tokens=decision_input_tokens,
                decision_latency_ms_total=decision_latency_ms_total,
                hint=hint,
            )

        if cancellation_check is not None:
            try:
                cancellation_check()
            except Exception as exc:
                if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                    raise asyncio.CancelledError() from exc
                raise

        # Step 0 observation: reuse cached snapshot when fresh, else capture once.
        xml = _peek_or_capture_snapshot(harness)
        if not isinstance(xml, str) or not xml.strip():
            return _done(
                "unavailable",
                "snapshot_unavailable",
                xml=None,
                hint="Failed to capture current Windows ui_snapshot. Verify the target window is active or call ui_snapshot directly.",
            )

        extraction = _safe_extract_candidates(harness, xml)
        if extraction is None:
            return _done(
                "unavailable",
                "snapshot_unavailable",
                xml=xml,
                hint="Current Windows ui_snapshot could not be parsed. Inspect ui_snapshot and act with explicit locators.",
            )
        if extraction.too_many_candidates:
            return _done(
                "unavailable",
                "too_many_candidates",
                xml=xml,
                hint=f"Current window has {extraction.total_found} candidates (limit {DEFAULT_MAX_CANDIDATES}). Use the returned ui_snapshot with explicit locators.",
            )

        fingerprint = snapshot_fingerprint(extraction.candidates)
        unchanged_streak = 0

        for step_num in range(1, max_steps + 1):
            if cancellation_check is not None:
                try:
                    cancellation_check()
                except Exception as exc:
                    if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                        raise asyncio.CancelledError() from exc
                    raise

            candidates = extraction.candidates
            candidates_by_key = {str(c.idx): c for c in candidates}
            click_targets = {str(c.idx): c.description for c in candidates if c.clickable}
            type_targets = {str(c.idx): c.description for c in candidates if c.editable}
            scroll_locator = _find_scrollable_locator(harness, xml, candidates)

            operations: dict[str, str] = {}
            if click_targets:
                operations["CLICK"] = "Click a visible interactive control (button, menu item, tab, link, checkbox, radio, list item)."
            if type_targets and text_inputs:
                operations["TYPE_TEXT"] = "Type one of the supplied text_inputs into an editable control."
            if merged_keys:
                operations["PRESS_KEY"] = "Press one of the supplied keyboard keys or shortcuts."
            if scroll_locator is not None:
                operations["SCROLL_DOWN"] = "Scroll down in the active scrollable container to reveal more controls."
                operations["SCROLL_UP"] = "Scroll up in the active scrollable container."
            operations["WAIT"] = "Wait briefly (500 ms) for an in-progress UI transition or page load to settle."
            operations["DONE"] = "All steps requested in the subgoal are visibly completed."
            operations["BLOCKED"] = "Cannot progress safely or unambiguously with the available controls/inputs."

            questions: list[ChoiceQuestion] = [
                ChoiceQuestion(
                    name="operation",
                    instructions=(
                        f"Given the subgoal '{subgoal}', the current compact UI element list, and recent_actions, "
                        "choose the single best next operation. Choose DONE as soon as the subgoal is achieved, "
                        "or BLOCKED if the required control is missing or ambiguous."
                    ),
                    choices=operations,
                )
            ]
            if len(click_targets) >= 2:
                questions.append(
                    ChoiceQuestion(
                        name="click_target",
                        instructions=f"If operation is CLICK, choose the candidate index to click next for subgoal '{subgoal}'.",
                        choices=click_targets,
                    )
                )
            if type_targets and text_inputs:
                if len(type_targets) >= 2:
                    questions.append(
                        ChoiceQuestion(
                            name="type_text_target",
                            instructions=f"If operation is TYPE_TEXT, choose the editable candidate index for subgoal '{subgoal}'.",
                            choices=type_targets,
                        )
                    )
                if len(text_inputs) >= 2:
                    questions.append(
                        ChoiceQuestion(
                            name="text_input_choice",
                            instructions=f"If operation is TYPE_TEXT, choose which text_input index to type for subgoal '{subgoal}'.",
                            choices={str(i): val for i, val in enumerate(text_inputs)},
                        )
                    )
            if len(merged_keys) >= 2:
                questions.append(
                    ChoiceQuestion(
                        name="key_choice",
                        instructions=f"If operation is PRESS_KEY, choose which key index to press for subgoal '{subgoal}'.",
                        choices={str(i): val for i, val in enumerate(merged_keys)},
                    )
                )

            compact_state = format_compact_decision_state(
                subgoal=subgoal,
                candidates=candidates,
                recent_actions=recent_actions,
                text_inputs=text_inputs,
                keys=merged_keys,
            )

            started = time.perf_counter()
            try:
                decision = await decision_model.decide(
                    DecisionRequest(
                        state=compact_state,
                        questions=tuple(questions),
                        timeout_seconds=DECISION_TIMEOUT_SECONDS,
                    )
                )
            except (EngineError, Exception):  # noqa: BLE001 - decision failures degrade safely without aborting the run.
                step_latency = int((time.perf_counter() - started) * 1000)
                decision_latency_ms_total += step_latency
                await _emit(
                    {
                        "decision_model": model_name,
                        "decision_latency_ms": step_latency,
                        "operation": None,
                        "confidence": None,
                        "target_confidence": None,
                        "status": "unavailable",
                        "reason": "decision_unavailable",
                        "input_tokens": None,
                    }
                )
                return _done(
                    "unavailable",
                    "decision_unavailable",
                    xml=xml,
                    hint="Decision service is temporarily unavailable. Continue directly using the returned ui_snapshot.",
                )

            step_latency = int((time.perf_counter() - started) * 1000)
            decision_calls += 1
            decision_latency_ms_total += step_latency
            if decision.model:
                model_name = decision.model
            step_tokens = decision.usage.input_tokens if decision.usage is not None else None
            if isinstance(step_tokens, int):
                decision_input_tokens += step_tokens

            operation = decision.choice_answers.get("operation", "BLOCKED")
            op_conf = decision.choice_confidences.get("operation", 0.0)

            if operation == "DONE":
                await _emit(
                    {
                        "decision_model": model_name,
                        "decision_latency_ms": step_latency,
                        "operation": "DONE",
                        "confidence": round(op_conf, 4),
                        "target_confidence": None,
                        "status": "done",
                        "reason": "subgoal_completed",
                        "input_tokens": step_tokens,
                    }
                )
                return _done(
                    "done",
                    "subgoal_completed",
                    xml=xml,
                    hint="Subgoal completed. Use the returned ui_snapshot to run deterministic assertions or continue.",
                )

            if operation == "BLOCKED" or operation not in operations:
                await _emit(
                    {
                        "decision_model": model_name,
                        "decision_latency_ms": step_latency,
                        "operation": operation,
                        "confidence": round(op_conf, 4),
                        "target_confidence": None,
                        "status": "blocked",
                        "reason": "model_blocked",
                        "input_tokens": step_tokens,
                    }
                )
                return _done(
                    "blocked",
                    "model_blocked",
                    xml=xml,
                    hint="Decision model reported BLOCKED. Inspect the returned ui_snapshot and handle the remaining steps directly.",
                )

            required_target_threshold = TARGET_CONFIDENCE_THRESHOLD
            if op_conf < OPERATION_CONFIDENCE_THRESHOLD:
                op_probs = decision.choice_probabilities.get("operation") or {}
                if _is_valid_interactive_split_vote(operation, op_conf, op_probs):
                    required_target_threshold = SPLIT_VOTE_TARGET_CONFIDENCE_THRESHOLD
                else:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": operation,
                            "confidence": round(op_conf, 4),
                            "target_confidence": None,
                            "status": "blocked",
                            "reason": "low_confidence",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "low_confidence",
                        xml=xml,
                        hint=f"Low operation confidence ({op_conf:.2f} < {OPERATION_CONFIDENCE_THRESHOLD}). Inspect ui_snapshot and act directly.",
                    )

            # Resolve target / auxiliary choice heads and enforce required_target_threshold.
            action_name: str
            action_params: dict[str, Any]
            target_desc: str
            target_conf: float | None = None
            compiled_locator: dict[str, Any] | None = None

            if operation == "CLICK":
                chosen_key, target_conf = _pick_choice(decision, "click_target", click_targets)
                if chosen_key is None or target_conf < required_target_threshold:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": operation,
                            "confidence": round(op_conf, 4),
                            "target_confidence": round(target_conf, 4) if target_conf is not None else None,
                            "status": "blocked",
                            "reason": "low_confidence",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "low_confidence",
                        xml=xml,
                        hint="Low click_target confidence. Inspect the returned ui_snapshot and click using an explicit locator.",
                    )
                cand = candidates_by_key[chosen_key]
                compiled_locator = harness.compile_decision_locator(xml, cand.idx)
                if not isinstance(compiled_locator, dict) or not compiled_locator:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": operation,
                            "confidence": round(op_conf, 4),
                            "target_confidence": round(target_conf, 4),
                            "status": "blocked",
                            "reason": "locator_compile_failed",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "locator_compile_failed",
                        xml=xml,
                        hint="Could not compile a unique stable locator for the selected click target. Use ui_snapshot directly.",
                    )
                action_name = "click_on"
                target_desc = cand.description
                action_params = {"locator": compiled_locator}

            elif operation == "TYPE_TEXT":
                chosen_key, target_conf = _pick_choice(decision, "type_text_target", type_targets)
                text_key, text_conf = _pick_choice(decision, "text_input_choice", {str(i): val for i, val in enumerate(text_inputs)})
                min_aux_conf = min(
                    target_conf if target_conf is not None else 0.0,
                    text_conf if text_conf is not None else 0.0,
                )
                if chosen_key is None or text_key is None or min_aux_conf < required_target_threshold:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": operation,
                            "confidence": round(op_conf, 4),
                            "target_confidence": round(min_aux_conf, 4),
                            "status": "blocked",
                            "reason": "low_confidence",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "low_confidence",
                        xml=xml,
                        hint="Low type_text target or text_input confidence. Inspect ui_snapshot and call type_text directly.",
                    )
                cand = candidates_by_key[chosen_key]
                compiled_locator = harness.compile_decision_locator(xml, cand.idx)
                if not isinstance(compiled_locator, dict) or not compiled_locator:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": operation,
                            "confidence": round(op_conf, 4),
                            "target_confidence": round(min_aux_conf, 4),
                            "status": "blocked",
                            "reason": "locator_compile_failed",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "locator_compile_failed",
                        xml=xml,
                        hint="Could not compile a unique stable locator for the selected editable control. Use ui_snapshot directly.",
                    )
                chosen_text = text_inputs[int(text_key)]
                target_conf = min_aux_conf
                action_name = "type_text"
                target_desc = f"{cand.description} <= {chosen_text!r}"
                action_params = {"locator": compiled_locator, "text": chosen_text, "clear": True}

            elif operation == "PRESS_KEY":
                key_idx, target_conf = _pick_choice(decision, "key_choice", {str(i): val for i, val in enumerate(merged_keys)})
                if key_idx is None or target_conf < required_target_threshold:
                    await _emit(
                        {
                            "decision_model": model_name,
                            "decision_latency_ms": step_latency,
                            "operation": operation,
                            "confidence": round(op_conf, 4),
                            "target_confidence": round(target_conf, 4) if target_conf is not None else None,
                            "status": "blocked",
                            "reason": "low_confidence",
                            "input_tokens": step_tokens,
                        }
                    )
                    return _done(
                        "blocked",
                        "low_confidence",
                        xml=xml,
                        hint="Low key_choice confidence. Call press_key directly.",
                    )
                chosen_key_chord = merged_keys[int(key_idx)]
                action_name = "press_key"
                target_desc = chosen_key_chord
                action_params = {"key": chosen_key_chord}

            elif operation in {"SCROLL_DOWN", "SCROLL_UP"}:
                assert scroll_locator is not None  # noqa: S101 - only offered when scroll_locator exists
                wheel_dist = -SCROLL_WHEEL_DIST if operation == "SCROLL_DOWN" else SCROLL_WHEEL_DIST
                compiled_locator = scroll_locator
                action_name = "scroll_on"
                target_desc = f"{operation} ({wheel_dist})"
                action_params = {"locator": scroll_locator, "wheel_dist": wheel_dist}

            else:  # WAIT
                action_name = "wait_ms"
                target_desc = f"wait {WAIT_STEP_MS}ms"
                action_params = {"duration_ms": WAIT_STEP_MS}

            # Dispatch standard platform action through StepRunner (full evidence + Strict YAML recording).
            try:
                _, step_result = harness_adapter.dispatch_capability_step(action_name, action_params)
            except Exception as exc:
                if getattr(exc, "fsq_evidence_fatal", False):
                    raise EngineError("evidence", "Durable execution evidence failed.") from None
                if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                    raise asyncio.CancelledError() from exc
                fresh_xml = _safe_capture_snapshot(harness) or xml
                return _done(
                    "blocked",
                    "step_failed",
                    xml=fresh_xml,
                    hint=f"Action {action_name} failed to dispatch ({type(exc).__name__}). Inspect the returned ui_snapshot.",
                )

            step_status = step_result.status
            await _emit(
                {
                    "decision_model": model_name,
                    "decision_latency_ms": step_latency,
                    "operation": operation,
                    "confidence": round(op_conf, 4),
                    "target_confidence": round(target_conf, 4) if target_conf is not None else None,
                    "status": step_status,
                    "reason": "step_executed" if step_status == "passed" else "step_failed",
                    "input_tokens": step_tokens,
                }
            )

            if step_status != "passed":
                steps_executed.append(
                    {
                        "step": step_num,
                        "operation": operation,
                        "action_name": action_name,
                        "target": target_desc,
                        "locator": compiled_locator,
                        "status": step_status,
                        "page_changed": None,
                    }
                )
                fresh_xml = _safe_capture_snapshot(harness) or xml
                return _done(
                    "blocked",
                    "step_failed",
                    xml=fresh_xml,
                    hint=f"Action {action_name} returned status '{step_status}' ({step_result.error_message or 'no details'}). Inspect ui_snapshot.",
                )

            # Post-action observation (single capture reused for fingerprint, next step, and exit handoff).
            next_xml = _safe_capture_snapshot(harness)
            if not isinstance(next_xml, str) or not next_xml.strip():
                steps_executed.append(
                    {
                        "step": step_num,
                        "operation": operation,
                        "action_name": action_name,
                        "target": target_desc,
                        "locator": compiled_locator,
                        "status": step_status,
                        "page_changed": None,
                    }
                )
                return _done(
                    "unavailable",
                    "snapshot_unavailable",
                    xml=None,
                    hint="Post-action ui_snapshot capture failed. Call ui_snapshot directly to verify window state.",
                )

            next_extraction = _safe_extract_candidates(harness, next_xml)
            if next_extraction is None:
                steps_executed.append(
                    {
                        "step": step_num,
                        "operation": operation,
                        "action_name": action_name,
                        "target": target_desc,
                        "locator": compiled_locator,
                        "status": step_status,
                        "page_changed": None,
                    }
                )
                return _done(
                    "unavailable",
                    "snapshot_unavailable",
                    xml=next_xml,
                    hint="Post-action ui_snapshot could not be parsed. Inspect ui_snapshot directly.",
                )
            if next_extraction.too_many_candidates:
                steps_executed.append(
                    {
                        "step": step_num,
                        "operation": operation,
                        "action_name": action_name,
                        "target": target_desc,
                        "locator": compiled_locator,
                        "status": step_status,
                        "page_changed": True,
                    }
                )
                return _done(
                    "unavailable",
                    "too_many_candidates",
                    xml=next_xml,
                    hint=f"Post-action window has {next_extraction.total_found} candidates (limit {DEFAULT_MAX_CANDIDATES}). Continue using the returned ui_snapshot.",
                )

            next_fp = snapshot_fingerprint(next_extraction.candidates)
            page_changed = next_fp != fingerprint
            steps_executed.append(
                {
                    "step": step_num,
                    "operation": operation,
                    "action_name": action_name,
                    "target": target_desc,
                    "locator": compiled_locator,
                    "status": step_status,
                    "page_changed": page_changed,
                }
            )
            recent_actions.append(
                {
                    "step": step_num,
                    "operation": operation,
                    "target": target_desc,
                    "page_changed": page_changed,
                }
            )
            xml, extraction, fingerprint = next_xml, next_extraction, next_fp

            if operation != "WAIT" and not page_changed:
                unchanged_streak += 1
            else:
                unchanged_streak = 0

            if unchanged_streak >= STALL_UNCHANGED_LIMIT:
                return _done(
                    "stalled",
                    "unchanged_fingerprint",
                    xml=xml,
                    hint=(
                        f"UI state remained unchanged across {STALL_UNCHANGED_LIMIT} consecutive actions. "
                        "Inspect the returned ui_snapshot (for example, check clipped menu items or dialogs) and continue directly."
                    ),
                )

        return _done(
            "max_steps",
            "step_budget_reached",
            xml=xml,
            hint=f"Reached max_steps={max_steps}. Inspect the returned ui_snapshot to either assert completion or continue.",
        )

    return ToolBinding(
        name=DECISION_SUBGOAL_TOOL_NAME,
        description=(
            "Execute a multi-step Windows UI interaction sequence locally using the fast Decision model "
            "(CLICK, TYPE_TEXT, PRESS_KEY, SCROLL_DOWN/UP, WAIT) and return all executed steps plus the latest full ui_snapshot XML. "
            "Every executed step is recorded into the Strict Case as a deterministic standard action."
        ),
        parameters_schema=parameters_schema,
        strict=True,
        invoke=invoke,
        on_invalid_input=_invalid_input,
    )


def _is_valid_interactive_split_vote(operation: str, op_conf: float, op_probs: dict[str, float]) -> bool:
    if operation not in INTERACTIVE_SPLIT_OPERATIONS or op_conf < SPLIT_VOTE_OPERATION_MIN_CONFIDENCE or not op_probs:
        return False
    if float(op_probs.get("DONE", 0.0)) >= SPLIT_VOTE_TERMINAL_MAX_PROBABILITY:
        return False
    if float(op_probs.get("BLOCKED", 0.0)) >= SPLIT_VOTE_TERMINAL_MAX_PROBABILITY:
        return False
    ranked = sorted(((str(k), float(v)) for k, v in op_probs.items()), key=lambda item: item[1], reverse=True)
    if len(ranked) < 2:
        return False
    top1_op, top1_prob = ranked[0]
    top2_op, top2_prob = ranked[1]
    return top1_op == operation and top2_op in INTERACTIVE_SPLIT_OPERATIONS and (top1_prob + top2_prob) >= SPLIT_VOTE_TOP2_COMBINED_THRESHOLD


def _pick_choice(decision: Any, head_name: str, choices: dict[str, str]) -> tuple[str | None, float]:
    if not choices:
        return None, 0.0
    if len(choices) == 1:
        return next(iter(choices)), 1.0
    chosen = decision.choice_answers.get(head_name)
    if chosen not in choices:
        return None, 0.0
    return chosen, float(decision.choice_confidences.get(head_name, 0.0))


def _peek_or_capture_snapshot(harness: Any) -> str | None:
    peek = getattr(harness, "peek_cached_decision_snapshot", None)
    if callable(peek):
        with suppress(Exception):
            cached = peek()
            if isinstance(cached, str) and cached.strip():
                return cached
    return _safe_capture_snapshot(harness)


def _safe_capture_snapshot(harness: Any) -> str | None:
    try:
        xml = harness.capture_decision_snapshot()
    except Exception:  # noqa: BLE001 - snapshot capture failures degrade safely.
        return None
    return xml if isinstance(xml, str) and xml.strip() else None


def _safe_extract_candidates(harness: Any, xml: str) -> Any | None:
    try:
        return harness.extract_decision_candidates(xml, max_candidates=DEFAULT_MAX_CANDIDATES)
    except Exception:  # noqa: BLE001 - XML parse errors degrade safely.
        return None


def _find_scrollable_locator(harness: Any, xml: str, candidates: tuple[Any, ...]) -> dict[str, Any] | None:
    for cand in candidates:
        if getattr(cand, "scrollable", False):
            loc = harness.compile_decision_locator(xml, cand.idx)
            if isinstance(loc, dict) and loc:
                return loc
    return None


def _format_result(
    *,
    status: str,
    reason: str,
    steps_executed: list[dict[str, Any]],
    ui_snapshot: str | None,
    model_name: str,
    decision_calls: int,
    decision_input_tokens: int,
    decision_latency_ms_total: int,
    hint: str,
) -> str:
    return json.dumps(
        {
            "tool_name": DECISION_SUBGOAL_TOOL_NAME,
            "status": status,
            "reason": reason,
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
