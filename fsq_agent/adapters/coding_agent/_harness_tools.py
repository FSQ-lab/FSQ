# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import asyncio
import hashlib
import itertools
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fsq_agent._capability_bootstrap import build_capability_registry
from fsq_agent.agent_engine import ChoiceQuestion, DecisionModel, DecisionRequest, EngineError, NoulQuestion, ToolBinding, ToolCall, ToolInputFailure
from fsq_agent.core import HarnessInterface, RuntimeSecretStore, StepRunner
from fsq_agent.core.interfaces import EvidenceJournalSink
from fsq_agent.models import (
    CapabilityDefinition,
    ConfigurationError,
    ExecutableStep,
    HarnessActionResult,
    HarnessContext,
    HarnessFunctionSchema,
    HarnessPlatform,
    PostActionDelaySettings,
    RunnerStepResult,
)

_SCOPED_VISUAL_CAPABILITIES = frozenset({"assert_with_ai", "inspect_with_ai"})
_RETRY_FIELD = "retry_of_step_execution_id"
_DECISION_CONTROL_FIELD = "control_description"
_DECISION_CAPABILITIES = frozenset({"click_on", "double_click_on", "right_click_on", "type_text", "hover_on", "scroll_on"})
_DECISION_IS_PRESENT_THRESHOLD = 0.85
_DECISION_CONFIDENCE_THRESHOLD = 0.90
_DECISION_AMBIGUOUS_MARGIN = 0.15
_DECISION_MAX_CANDIDATES = 200
_DECISION_TIMEOUT_SECONDS = 10.0
_DECISION_NONE_CHOICE = "NONE"


def _validated_write_budget(value: object) -> dict[str, int] | None:
    keys = {"max", "used", "remaining", "charged"}
    if not isinstance(value, dict) or value.keys() != keys:
        return None
    receipt = dict(value)
    if any(type(number) is not int or number < 0 for number in receipt.values()):
        return None
    if receipt["used"] > receipt["max"] or receipt["remaining"] != receipt["max"] - receipt["used"] or receipt["charged"] not in {0, 1}:
        return None
    return receipt


class _DispatchTrackingHarness:
    def __init__(self, harness: HarnessInterface) -> None:
        self._harness = harness
        self.step_id: str | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._harness, name)

    def invoke_action(self, step: ExecutableStep, context: HarnessContext) -> HarnessActionResult:
        self.step_id = step.step_id
        return self._harness.invoke_action(step, context)


class HarnessToolAdapter:
    def __init__(
        self,
        harness: HarnessInterface,
        *,
        run_id: str,
        reserved_tool_names: set[str] | None = None,
        post_action_delay_seconds: PostActionDelaySettings | None = None,
        runtime_secret_store: RuntimeSecretStore | None = None,
        platform: HarnessPlatform = "android",
        evidence_sink: EvidenceJournalSink | None = None,
        cancellation_check=None,
        capture_action_before: bool = False,
        decision_model: DecisionModel | None = None,
        decision_control_selection_enabled: bool = True,
        on_decision_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        self.cancellation_check = cancellation_check
        self.harness = harness
        self.run_id = run_id
        self._capability_registry = build_capability_registry(platform=platform)
        self._platform = platform
        self._decision_model = decision_model
        self._decision_control_selection_enabled = decision_control_selection_enabled
        self._on_decision_event = on_decision_event
        self._dispatch = _DispatchTrackingHarness(harness)
        self.runner = StepRunner(
            harness=self._dispatch,
            capability_registry=self._capability_registry,
            post_action_delay_seconds=post_action_delay_seconds,
            runtime_secret_store=runtime_secret_store,
            evidence_sink=evidence_sink,
            cancellation_check=cancellation_check,
            capture_action_before=capture_action_before,
        )
        self.reserved_tool_names = reserved_tool_names or set()
        self._counter = itertools.count(1)
        self._capture_retry: tuple[RunnerStepResult, bytes] | None = None
        self._capability_snapshot = self._capability_registry.snapshot()
        self.schemas = self._discover_schemas()
        self.schemas_by_name = {schema.name: schema for schema in self.schemas}

    @property
    def tool_names(self) -> set[str]:
        return set(self.schemas_by_name)

    def eligible_scoped_visual_tools(self) -> tuple[str, ...]:
        try:
            if getattr(self._dispatch, "visual_ai_eligible", None) is not True:
                return ()
            available = getattr(self._dispatch, "available_scoped_visual_tools", ())
        except Exception:  # noqa: BLE001 - unavailable optional host signals deny probing.
            return ()
        if not isinstance(available, (tuple, frozenset)):
            return ()
        return tuple(sorted(schema.name for schema in self.schemas if (name := self._capability_name(schema)) in _SCOPED_VISUAL_CAPABILITIES and name in available))

    def decision_control_selection_active(self) -> bool:
        return any(self._supports_decision_control_selection(schema) for schema in self.schemas)

    def build_tools(self) -> list[ToolBinding]:
        return [
            ToolBinding(
                name=schema.name,
                description=schema.description or f"Run platform action {schema.name} through the active harness.",
                parameters_schema=self._tool_schema(schema),
                strict=True,
                invoke=self._handler_for(schema),
                on_invalid_input=self._invalid_input_handler_for(schema),
            )
            for schema in self.schemas
        ]

    def _supports_capture_retry(self, schema: HarnessFunctionSchema) -> bool:
        capability = self._capability_for_schema(schema)
        return capability is not None and capability.executor_kind == "driver" and capability.step_kind in {"action", "setup", "teardown", "assertion"}

    def _supports_decision_control_selection(self, schema: HarnessFunctionSchema) -> bool:
        if self._platform != "windows" or not self._decision_control_selection_enabled or self._decision_model is None:
            return False
        if self._capability_name(schema) not in _DECISION_CAPABILITIES:
            return False
        return all(callable(getattr(self.harness, attr, None)) for attr in ("capture_decision_snapshot", "extract_decision_candidates", "compile_decision_locator"))

    def _tool_schema(self, schema: HarnessFunctionSchema) -> dict[str, Any]:
        params = self._retry_schema(schema)
        if not self._supports_decision_control_selection(schema):
            return params
        properties = dict(params.get("properties", {}))
        if "locator" in properties and isinstance(properties["locator"], dict):
            properties["locator"] = _nullable_property_schema(properties["locator"])
        properties[_DECISION_CONTROL_FIELD] = {
            "type": ["string", "null"],
            "description": (
                "Optional concise description of the target Windows UI control "
                "(for example, 'Save button in Save As dialog'). "
                "Mutually exclusive with locator and point. Pass null when supplying locator or point."
            ),
        }
        return {**params, "properties": properties}

    def _retry_schema(self, schema: HarnessFunctionSchema) -> dict[str, Any]:
        params = schema.params_json_schema
        if not self._supports_capture_retry(schema):
            return params
        return {
            **params,
            "properties": {
                **params.get("properties", {}),
                _RETRY_FIELD: {
                    "type": ["string", "null"],
                    "description": "Null for a new call. Only when safe to repeat after a required capture failure, provide the previous step_execution_id and repeat the exact same arguments.",
                },
            },
        }

    @staticmethod
    def _argument_digest(params: dict[str, Any]) -> bytes:
        return hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).digest()

    @staticmethod
    def _extract_retry(params: dict[str, Any], *, supported: bool) -> tuple[dict[str, Any], str | None]:
        if _RETRY_FIELD not in params:
            return params, None
        if not supported:
            raise ValueError("This tool does not accept capture retry references.")
        params = dict(params)
        reference = params.pop(_RETRY_FIELD)
        if reference is not None and (not isinstance(reference, str) or not reference):
            raise ValueError("Capture retry reference must be a nonempty execution ID or null.")
        return params, reference

    def _select_retry(self, reference: str, action_name: str, params: dict[str, Any]) -> RunnerStepResult:
        candidate = self._capture_retry
        if candidate is not None:
            previous, digest = candidate
            if reference == previous.step_execution_id and previous.action_name == action_name and self._argument_digest(params) == digest:
                return previous
        raise ValueError("Capture retry must reference the latest eligible execution of the same tool with the same arguments.")

    def run_step_with_capability_result(self, run_id: str, step: ExecutableStep):
        self._dispatch.step_id = None
        capability = self._capability_snapshot.resolve(step.action_name)
        if capability is None or capability.executor_kind != "common":
            self._capture_retry = None
        result = self.runner.run_step(run_id=run_id, step=step)
        return result, self.runner.last_capability_execution_result

    def _discover_schemas(self) -> list[HarnessFunctionSchema]:
        try:
            schemas = self.harness.action_space()
        # Harness plugins may raise backend-specific exceptions that must become configuration errors.
        except Exception as exc:
            raise ConfigurationError("Harness action-space discovery failed.", context={"error": str(exc)}) from exc
        names: set[str] = set()
        for schema in schemas:
            if schema.name in names:
                raise ConfigurationError("Harness action-space contains duplicate tool names.", context={"tool_name": schema.name})
            if schema.name in self.reserved_tool_names:
                raise ConfigurationError("Harness action-space conflicts with a local tool name.", context={"tool_name": schema.name})
            names.add(schema.name)
        return schemas

    def _invalid_input_handler_for(self, schema: HarnessFunctionSchema):
        async def reject(failure: ToolInputFailure) -> str:
            return self._format_failure(schema, ValueError(failure.message), 0)

        return reject

    def _handler_for(self, schema: HarnessFunctionSchema):
        supports_retry = self._supports_capture_retry(schema)
        supports_decision = self._supports_decision_control_selection(schema)

        async def invoke(call: ToolCall) -> str:
            started = time.perf_counter()
            self._dispatch.step_id = None
            try:
                if self.cancellation_check is not None:
                    self.cancellation_check()
                params, reference = self._extract_retry(call.arguments, supported=supports_retry)
                params, control_description = self._extract_control_description(params, supported=supports_decision)
                if control_description is not None:
                    resolved_locator, unresolved_payload = await self._resolve_control_description(schema, control_description)
                    if unresolved_payload is not None:
                        return json.dumps(unresolved_payload, ensure_ascii=False, default=str)
                    params["locator"] = resolved_locator
                self._validate_arguments(schema, params)
                action_name = self._capability_name(schema)
                previous = self._select_retry(reference, action_name, params) if reference is not None else None
                step = ExecutableStep(
                    step_id=f"agent-{schema.name}-{next(self._counter)}",
                    source_step_id=previous.source_step_id if previous is not None else None,
                    invocation_path=previous.invocation_path if previous is not None else (),
                    attempt_index=previous.attempt_index + 1 if previous is not None else 1,
                    kind=self._step_kind(schema),
                    action_name=action_name,
                    params=params,
                    metadata={
                        "run_id": self.run_id,
                        "tool_origin": self._tool_origin(schema),
                        "tool_name": schema.name,
                        "capability_name": action_name,
                        "executor_kind": schema.metadata.get("executor_kind"),
                        "replay": schema.metadata.get("replay"),
                        "platform": schema.platform,
                        "driver_method": schema.driver_method,
                        "fsq_action_name": schema.fsq_action_name,
                        "authored_action_name": schema.fsq_action_name,
                        "schema_metadata": schema.metadata,
                    },
                )
                result, _ = self.run_step_with_capability_result(self.run_id, step)
                if (
                    supports_retry
                    and result.status == "failed"
                    and result.failure_category == "artifact_error"
                    and result.action_status == "passed"
                    and result.evidence_errors
                    and result.step_execution_id
                    and result.source_step_id
                    and result.invocation_path
                ):
                    self._capture_retry = (result, self._argument_digest(params))
                return self._format_runner_result(schema, step, result, int((time.perf_counter() - started) * 1000), dispatched_step_id=self._dispatch.step_id)
            # Tool transport must convert arbitrary capability failures into structured results.
            except Exception as exc:
                if getattr(exc, "fsq_evidence_fatal", False):
                    raise EngineError("evidence", "Durable execution evidence failed.") from None
                if type(exc).__name__ in {"TaskCancelledError", "ExecutionCancelled", "RunCancelled"}:
                    raise asyncio.CancelledError() from exc
                return self._format_failure(schema, exc, int((time.perf_counter() - started) * 1000), step_id=self._dispatch.step_id)

        return invoke

    @staticmethod
    def _extract_control_description(params: dict[str, Any], *, supported: bool) -> tuple[dict[str, Any], str | None]:
        if _DECISION_CONTROL_FIELD not in params:
            if supported and params.get("locator") is None and params.get("point") is None:
                raise ValueError("Provide exactly one target selector: locator, point, or control_description.")
            return params, None
        params = dict(params)
        raw_description = params.pop(_DECISION_CONTROL_FIELD)
        if raw_description is None:
            if supported and params.get("locator") is None and params.get("point") is None:
                raise ValueError("Provide exactly one target selector: locator, point, or control_description.")
            return params, None
        if not supported:
            raise ValueError("This tool does not accept control_description.")
        if not isinstance(raw_description, str) or not raw_description.strip():
            raise ValueError("control_description must be a non-empty string or null.")
        if params.get("locator") is not None or params.get("point") is not None:
            raise ValueError("control_description is mutually exclusive with locator and point.")
        if "locator" in params and params["locator"] is None:
            params.pop("locator")
        if "point" in params and params["point"] is None:
            params.pop("point")
        return params, raw_description.strip()

    async def _emit_decision_metrics(self, metrics: dict[str, Any]) -> None:
        if self._on_decision_event is None:
            return
        outcome = self._on_decision_event(metrics)
        if outcome is not None:
            await outcome

    async def _resolve_control_description(
        self,
        schema: HarnessFunctionSchema,
        control_description: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        started = time.perf_counter()
        decision_model = self._decision_model
        assert decision_model is not None  # noqa: S101 - guarded by _supports_decision_control_selection
        model_name = decision_model.model_name

        async def _unresolved(
            reason: str,
            *,
            hint: str,
            is_present: float | None = None,
            confidence: float | None = None,
            top_candidates: list[dict[str, Any]] | None = None,
            input_tokens: int | None = None,
        ) -> tuple[None, dict[str, Any]]:
            latency_ms = int((time.perf_counter() - started) * 1000)
            await self._emit_decision_metrics(
                {
                    "decision_model": model_name,
                    "decision_latency_ms": latency_ms,
                    "is_present": round(is_present, 4) if is_present is not None else None,
                    "confidence": round(confidence, 4) if confidence is not None else None,
                    "resolved": False,
                    "reason": reason,
                    "input_tokens": input_tokens,
                }
            )
            payload: dict[str, Any] = {
                "tool_name": schema.name,
                "capability_name": self._capability_name(schema),
                "status": "not_resolved",
                "reason": reason,
                "is_present": round(is_present, 4) if is_present is not None else None,
                "confidence": round(confidence, 4) if confidence is not None else None,
                "top_candidates": top_candidates or [],
                "hint": hint,
                "duration_ms": latency_ms,
            }
            return None, payload

        try:
            xml = self.harness.capture_decision_snapshot()
        except Exception:  # noqa: BLE001 - snapshot capture failure degrades safely without UI action.
            xml = None
        if not isinstance(xml, str) or not xml.strip():
            return await _unresolved(
                "snapshot_unavailable",
                hint="Failed to capture current Windows ui_snapshot. Call ui_snapshot explicitly or verify the target window is active.",
            )

        try:
            extraction = self.harness.extract_decision_candidates(xml, max_candidates=_DECISION_MAX_CANDIDATES)
        except Exception:  # noqa: BLE001 - XML parse errors degrade safely without UI action.
            return await _unresolved(
                "snapshot_unavailable",
                hint="Current Windows ui_snapshot could not be parsed. Call ui_snapshot explicitly to inspect controls.",
            )
        if extraction.too_many_candidates:
            return await _unresolved(
                "too_many_candidates",
                hint=f"Current window has {extraction.total_found} candidates (limit {_DECISION_MAX_CANDIDATES}). Call ui_snapshot and provide an explicit locator.",
            )
        if not extraction.candidates:
            return await _unresolved(
                "not_present",
                hint="No interactive or named controls were found in the current window. Call ui_snapshot to inspect window state.",
            )

        choices: dict[str, str] = {
            _DECISION_NONE_CHOICE: "Target control is not present in the current UI snapshot or is ambiguous.",
        }
        candidates_by_key: dict[str, Any] = {}
        for candidate in extraction.candidates:
            key = str(candidate.idx)
            choices[key] = candidate.description
            candidates_by_key[key] = candidate

        state = f"Action: {self._capability_name(schema)}\nTarget control description: {control_description}\n\nWindows UI Snapshot XML:\n{xml}"
        request = DecisionRequest(
            state=state,
            questions=(
                NoulQuestion(
                    name="is_present",
                    instructions=(f"Does the current Windows UI snapshot contain a single unambiguous control matching '{control_description}'?"),
                ),
                ChoiceQuestion(
                    name="el",
                    instructions=(f"Select the single candidate index that best matches '{control_description}', or select NONE if the control is absent or ambiguous."),
                    choices=choices,
                ),
            ),
            timeout_seconds=_DECISION_TIMEOUT_SECONDS,
        )
        try:
            decision = await decision_model.decide(request)
        except (EngineError, Exception):  # noqa: BLE001 - decision failures degrade safely without aborting the task.
            return await _unresolved(
                "decision_unavailable",
                hint="Decision service is temporarily unavailable. Call ui_snapshot and use an explicit locator.",
            )

        is_present = decision.noul_answers.get("is_present", 0.0)
        chosen_key = decision.choice_answers.get("el", _DECISION_NONE_CHOICE)
        confidence = decision.choice_confidences.get("el", 0.0)
        probs = decision.choice_probabilities.get("el", {})
        input_tokens = decision.usage.input_tokens if decision.usage is not None else None
        top_candidates = _top_candidate_summaries(candidates_by_key, probs, limit=3)

        if chosen_key == _DECISION_NONE_CHOICE:
            return await _unresolved(
                "not_present",
                hint="Target control does not appear in the current view. Navigate/scroll/expand first, or call ui_snapshot.",
                is_present=is_present,
                confidence=confidence,
                top_candidates=top_candidates,
                input_tokens=input_tokens,
            )

        if is_present < _DECISION_IS_PRESENT_THRESHOLD or confidence < _DECISION_CONFIDENCE_THRESHOLD:
            non_none_probs = sorted(
                (prob for key, prob in probs.items() if key != _DECISION_NONE_CHOICE),
                reverse=True,
            )
            if len(non_none_probs) >= 2 and (non_none_probs[0] - non_none_probs[1]) < _DECISION_AMBIGUOUS_MARGIN:
                reason = "ambiguous"
                hint = "Multiple similar controls match. Refine control_description with parent/dialog context or call ui_snapshot."
            else:
                reason = "low_confidence"
                hint = "Low confidence match. Refine control_description or call ui_snapshot to choose an explicit locator."
            return await _unresolved(
                reason,
                hint=hint,
                is_present=is_present,
                confidence=confidence,
                top_candidates=top_candidates,
                input_tokens=input_tokens,
            )

        try:
            chosen_idx = int(chosen_key)
        except ValueError:
            return await _unresolved(
                "locator_not_unique",
                hint="Selected candidate index was invalid. Call ui_snapshot and provide an explicit locator.",
                is_present=is_present,
                confidence=confidence,
                top_candidates=top_candidates,
                input_tokens=input_tokens,
            )

        compiled_locator = self.harness.compile_decision_locator(xml, chosen_idx)
        if not isinstance(compiled_locator, dict) or not compiled_locator:
            return await _unresolved(
                "locator_not_unique",
                hint="Could not compile a unique stable WindowsLocator for the selected control. Call ui_snapshot and supply an explicit locator.",
                is_present=is_present,
                confidence=confidence,
                top_candidates=top_candidates,
                input_tokens=input_tokens,
            )

        latency_ms = int((time.perf_counter() - started) * 1000)
        await self._emit_decision_metrics(
            {
                "decision_model": decision.model or model_name,
                "decision_latency_ms": latency_ms,
                "is_present": round(is_present, 4),
                "confidence": round(confidence, 4),
                "resolved": True,
                "reason": "resolved",
                "input_tokens": input_tokens,
            }
        )
        return compiled_locator, None

    @staticmethod
    def _validate_arguments(schema: HarnessFunctionSchema, params: dict[str, object]) -> None:
        root = schema.params_json_schema
        pending = [root]
        seen: set[int] = set()
        declared: set[str] = set()
        closed = False
        while pending:
            current = pending.pop()
            if not isinstance(current, dict):
                raise TypeError("Invalid published tool parameter schema.")
            if id(current) in seen:
                continue
            seen.add(id(current))
            properties = current.get("properties", {})
            if not isinstance(properties, dict):
                raise TypeError("Invalid published tool parameter properties.")
            declared.update(properties)
            closed = closed or current.get("additionalProperties") is False
            if "$ref" in current:
                reference = current["$ref"]
                if not isinstance(reference, str) or not reference.startswith("#/"):
                    raise ValueError("Invalid published tool parameter reference.")
                resolved: object = root
                for key in reference[2:].split("/"):
                    if not isinstance(resolved, dict):
                        raise TypeError("Invalid published tool parameter reference target.")
                    resolved = resolved[key]
                pending.append(resolved)
            if "allOf" in current:
                variants = current["allOf"]
                if not isinstance(variants, list) or len(variants) != 1:
                    raise ValueError("Unsupported published tool parameter composition.")
                pending.extend(variants)
        if closed and params.keys() - declared:
            raise ValueError("Tool arguments contain fields outside the published schema.")

    def _capability_name(self, schema: HarnessFunctionSchema) -> str:
        value = schema.metadata.get("capability_name")
        if isinstance(value, str) and value:
            return value
        capability = self._capability_for_schema(schema)
        return capability.name if capability is not None else schema.driver_method

    def _step_kind(self, schema: HarnessFunctionSchema):
        value = schema.metadata.get("step_kind")
        if value in {"action", "assertion", "observation", "diagnostic", "setup", "teardown"}:
            return value
        capability = self._capability_for_schema(schema)
        if capability is not None:
            return capability.step_kind
        return "action"

    def _capability_for_schema(self, schema: HarnessFunctionSchema) -> CapabilityDefinition | None:
        return self._capability_snapshot.resolve(schema.fsq_action_name or schema.driver_method)

    def _format_runner_result(
        self,
        schema: HarnessFunctionSchema,
        step: ExecutableStep,
        runner_result: RunnerStepResult,
        duration_ms: int,
        *,
        dispatched_step_id: str | None,
    ) -> str:
        step_kind = self._step_kind(schema)
        artifact_refs = self._artifact_refs(runner_result)
        result_summary = self._result_summary(schema, step, runner_result, artifact_refs)
        invoke_metadata = self._invoke_metadata(runner_result)
        payload = {
            "tool_name": schema.name,
            "tool_origin": self._tool_origin(schema),
            "capability_name": self._capability_name(schema),
            "executor_kind": schema.metadata.get("executor_kind"),
            "step_kind": step_kind,
            "replay": schema.metadata.get("replay"),
            "safe_replay_params": invoke_metadata.get("safe_replay_params"),
            "platform": schema.platform,
            "driver_method": schema.driver_method,
            "fsq_action_name": schema.fsq_action_name,
            "status": runner_result.status,
            "failure_category": runner_result.failure_category,
            "error_message": runner_result.error_message,
            "duration_ms": runner_result.duration_ms or duration_ms,
            "result": result_summary,
            "metadata": schema.metadata,
            "runner_step_id": runner_result.step_id,
            "source_step_id": runner_result.source_step_id,
            "step_execution_id": runner_result.step_execution_id,
            "runner_result": runner_result.model_dump(mode="json"),
            "artifact_refs": artifact_refs,
        }
        if payload["safe_replay_params"] is None:
            del payload["safe_replay_params"]
        return json.dumps(self._with_write_budget(payload, step_id=dispatched_step_id), ensure_ascii=False, default=str)

    def _result_summary(
        self,
        schema: HarnessFunctionSchema,
        step: ExecutableStep,
        runner_result: RunnerStepResult,
        artifact_refs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        step_kind = self._step_kind(schema)
        invoke_metadata = self._invoke_metadata(runner_result)
        metadata: dict[str, Any] = {
            "tool_origin": self._tool_origin(schema),
            "tool_name": schema.name,
            "capability_name": self._capability_name(schema),
            "executor_kind": schema.metadata.get("executor_kind"),
            "step_kind": step_kind,
            "replay": schema.metadata.get("replay"),
            "platform": schema.platform,
            "driver_method": schema.driver_method,
            "fsq_action_name": schema.fsq_action_name,
            "schema_metadata": schema.metadata,
        }
        harness_metadata = invoke_metadata.get("harness_metadata")
        if isinstance(harness_metadata, dict):
            metadata["harness_metadata"] = harness_metadata
        return {
            "status": runner_result.status,
            "action_name": step.action_name,
            "duration_ms": runner_result.duration_ms,
            "output": invoke_metadata.get("harness_output"),
            "artifact_refs": artifact_refs,
            "error_message": runner_result.error_message,
            "failure_category": runner_result.failure_category,
            "metadata": metadata,
        }

    def _invoke_metadata(self, runner_result: RunnerStepResult) -> dict[str, Any]:
        for phase_report in runner_result.phase_reports:
            if phase_report.phase == "invoke":
                return dict(phase_report.metadata)
        return {}

    def _artifact_refs(self, runner_result: RunnerStepResult) -> list[dict[str, Any]]:
        refs: list[dict[str, Any]] = []
        for phase_report in runner_result.phase_reports:
            refs.extend(ref.model_dump(mode="json") for ref in phase_report.artifact_refs)
        return refs

    def _with_write_budget(self, payload: dict[str, Any], *, step_id: str | None) -> dict[str, Any]:
        try:
            query = getattr(self.harness, "write_budget_status", None)
            if query is None:
                return payload
            receipt = _validated_write_budget(query(step_id=step_id))
            if receipt is not None and step_id is None and receipt["charged"] != 0:
                receipt = None
        except Exception:  # noqa: BLE001 - Optional diagnostic hooks must not replace the primary result or expose their exception text.
            payload["write_budget_unavailable"] = "hook_failed"
        else:
            if receipt is None:
                payload["write_budget_unavailable"] = "invalid_receipt"
            else:
                payload["write_budget"] = receipt
        return payload

    def _format_failure(self, schema: HarnessFunctionSchema, error: Exception, duration_ms: int, *, step_id: str | None = None) -> str:
        error_message = str(error) or error.__class__.__name__
        action_name = self._capability_name(schema)
        step_kind = self._step_kind(schema)
        payload = {
            "tool_name": schema.name,
            "tool_origin": self._tool_origin(schema),
            "capability_name": action_name,
            "executor_kind": schema.metadata.get("executor_kind"),
            "step_kind": step_kind,
            "replay": schema.metadata.get("replay"),
            "platform": schema.platform,
            "driver_method": schema.driver_method,
            "fsq_action_name": schema.fsq_action_name,
            "status": "failed",
            "failure_category": "harness_error",
            "error_message": error_message,
            "duration_ms": duration_ms,
            "result": {
                "status": "failed",
                "action_name": action_name,
                "artifact_refs": [],
                "error_message": error_message,
                "failure_category": "harness_error",
                "metadata": {
                    "tool_origin": self._tool_origin(schema),
                    "tool_name": schema.name,
                    "capability_name": action_name,
                    "executor_kind": schema.metadata.get("executor_kind"),
                    "step_kind": step_kind,
                    "replay": schema.metadata.get("replay"),
                    "platform": schema.platform,
                    "driver_method": schema.driver_method,
                    "fsq_action_name": schema.fsq_action_name,
                    "schema_metadata": schema.metadata,
                },
            },
            "metadata": schema.metadata,
            "artifact_refs": [],
        }
        return json.dumps(self._with_write_budget(payload, step_id=step_id), ensure_ascii=False, default=str)

    def _tool_origin(self, schema: HarnessFunctionSchema) -> str:
        return "common" if schema.metadata.get("executor_kind") == "common" else "platform"


def _nullable_property_schema(prop: dict[str, Any]) -> dict[str, Any]:
    prop_type = prop.get("type")
    if isinstance(prop_type, list):
        if "null" in prop_type:
            return prop
        return {**prop, "type": [*prop_type, "null"]}
    if isinstance(prop_type, str):
        if prop_type == "null":
            return prop
        return {**prop, "type": [prop_type, "null"]}
    any_of = prop.get("anyOf")
    if isinstance(any_of, list):
        if any(isinstance(item, dict) and item.get("type") == "null" for item in any_of):
            return prop
        return {**prop, "anyOf": [*any_of, {"type": "null"}]}
    description = prop.get("description")
    wrapped: dict[str, Any] = {"anyOf": [{k: v for k, v in prop.items() if k != "description"}, {"type": "null"}]}
    if isinstance(description, str):
        wrapped["description"] = description
    return wrapped


def _top_candidate_summaries(candidates_by_key: dict[str, Any], probs: dict[str, float], *, limit: int = 3) -> list[dict[str, Any]]:
    ranked = sorted(
        candidates_by_key.items(),
        key=lambda item: probs.get(item[0], 0.0),
        reverse=True,
    )
    summaries: list[dict[str, Any]] = []
    for key, candidate in ranked[:limit]:
        summaries.append(
            {
                "idx": candidate.idx,
                "description": candidate.description,
                "probability": round(probs.get(key, 0.0), 4),
            }
        )
    return summaries
