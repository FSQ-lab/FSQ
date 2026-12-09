# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import httpx

from ._contracts import (
    ChoiceQuestion,
    DecisionRequest,
    DecisionResult,
    DecisionUsage,
    EngineError,
    NoulQuestion,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

DEFAULT_DECISION_MODEL = "microsoft-decision-1-1"
DEFAULT_DECISION_TIMEOUT_SECONDS = 10.0


class SystemOneDecisionModel:
    """Private HTTPX-backed client for non-generative POST /v1/systemone decisions."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = DEFAULT_DECISION_MODEL,
        default_headers: Mapping[str, str] | None = None,
        timeout_seconds: float = DEFAULT_DECISION_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        normalized_url = base_url.strip().rstrip("/")
        if not normalized_url:
            raise EngineError("invalid_request", "Decision model base URL is required.", reason="invalid_configuration")
        normalized_key = api_key.strip()
        if not normalized_key:
            raise EngineError("invalid_request", "Decision model credential is required.", reason="invalid_configuration")
        normalized_model = model.strip()
        if not normalized_model:
            raise EngineError("invalid_request", "Decision model name is required.", reason="invalid_configuration")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise EngineError("invalid_request", "Decision model timeout must be positive.", reason="invalid_configuration")

        self._base_url = normalized_url
        self._api_key = normalized_key
        self._model = normalized_model
        self._default_headers = {str(key): str(value) for key, value in (default_headers or {}).items()}
        self._timeout_seconds = float(timeout_seconds)
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    @property
    def model_name(self) -> str:
        return self._model

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            headers = {
                "content-type": "application/json",
                **self._default_headers,
                "authorization": f"Bearer {self._api_key}",
            }
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=self._timeout_seconds,
                transport=self._transport,
            )
        return self._client

    async def decide(self, request: DecisionRequest) -> DecisionResult:
        payload = self._build_payload(request)
        timeout = self._resolve_timeout(request.timeout_seconds)
        client = self._get_client()
        try:
            response = await client.post("/v1/systemone", json=payload, timeout=timeout)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise EngineError("timeout", "Decision model request timed out.", reason="timeout") from exc
        except httpx.HTTPStatusError as exc:
            raise _classify_http_status_error(exc.response.status_code) from exc
        except httpx.HTTPError as exc:
            raise EngineError("network", "Decision model transport failed.", reason="network") from exc

        try:
            body = response.json()
        except (TypeError, ValueError) as exc:
            raise EngineError("malformed_response", "Decision model returned non-JSON output.", reason="malformed_response") from exc
        return self._parse_response(body, request)

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        if client is not None and not client.is_closed:
            await client.aclose()

    def _resolve_timeout(self, override: float | None) -> float:
        if override is None:
            return self._timeout_seconds
        if not math.isfinite(override) or override <= 0:
            raise EngineError("invalid_request", "Decision request timeout must be positive.", reason="invalid_request")
        return float(override)

    def _build_payload(self, request: DecisionRequest) -> dict[str, Any]:
        if not isinstance(request.state, str) or not request.state.strip():
            raise EngineError("invalid_request", "Decision request state must be non-empty.", reason="invalid_request")
        if not request.questions:
            raise EngineError("invalid_request", "Decision request must include at least one question.", reason="invalid_request")
        questions: dict[str, dict[str, Any]] = {}
        for question in request.questions:
            if not isinstance(question.name, str) or not question.name.strip():
                raise EngineError("invalid_request", "Decision question name must be non-empty.", reason="invalid_request")
            name = question.name.strip()
            if name in questions:
                raise EngineError("invalid_request", f"Duplicate decision question name: {name}.", reason="invalid_request")
            if not isinstance(question.instructions, str) or not question.instructions.strip():
                raise EngineError("invalid_request", f"Decision question '{name}' requires instructions.", reason="invalid_request")
            if isinstance(question, NoulQuestion):
                spec: dict[str, Any] = {"type": "noul", "instructions": question.instructions.strip()}
                if question.criteria is not None and question.criteria.strip():
                    spec["criteria"] = question.criteria.strip()
                questions[name] = spec
            elif isinstance(question, ChoiceQuestion):
                if len(question.choices) < 2:
                    raise EngineError("invalid_request", f"Choice question '{name}' requires at least two choices.", reason="invalid_request")
                choices: dict[str, str] = {}
                for key, desc in question.choices.items():
                    if not isinstance(key, str) or not key.strip() or not isinstance(desc, str) or not desc.strip():
                        raise EngineError("invalid_request", f"Choice question '{name}' contains an invalid choice entry.", reason="invalid_request")
                    choices[key.strip()] = desc.strip()
                spec = {"type": "choice", "instructions": question.instructions.strip(), "choices": choices}
                if question.criteria is not None and question.criteria.strip():
                    spec["criteria"] = question.criteria.strip()
                questions[name] = spec
            else:
                raise EngineError("invalid_request", "Unsupported decision question type.", reason="invalid_request")
        return {
            "model": self._model,
            "state": request.state,
            "questions": questions,
        }

    def _parse_response(self, body: object, request: DecisionRequest) -> DecisionResult:
        if not isinstance(body, dict):
            raise EngineError("malformed_response", "Decision model response must be a JSON object.", reason="malformed_response")
        answers = body.get("answers")
        if not isinstance(answers, dict):
            raise EngineError("malformed_response", "Decision model response is missing answers.", reason="malformed_response")

        noul_answers: dict[str, float] = {}
        choice_answers: dict[str, str] = {}
        choice_confidences: dict[str, float] = {}
        choice_probabilities: dict[str, dict[str, float]] = {}

        for question in request.questions:
            name = question.name.strip()
            raw_answer = answers.get(name)
            if not isinstance(raw_answer, dict):
                raise EngineError("malformed_response", f"Decision model response is missing answer '{name}'.", reason="malformed_response")
            if isinstance(question, NoulQuestion):
                noul_answers[name] = _parse_noul_probability(raw_answer, name)
            else:
                choice, confidence, probs = _parse_choice_answer(raw_answer, question, name)
                choice_answers[name] = choice
                choice_confidences[name] = confidence
                choice_probabilities[name] = probs

        usage = _parse_usage(body.get("usage"))
        model_value = body.get("model")
        model_name = model_value.strip() if isinstance(model_value, str) and model_value.strip() else self._model
        return DecisionResult(
            noul_answers=noul_answers,
            choice_answers=choice_answers,
            choice_confidences=choice_confidences,
            choice_probabilities=choice_probabilities,
            usage=usage,
            model=model_name,
        )


def _classify_http_status_error(status_code: int) -> EngineError:
    if status_code in {401, 403}:
        return EngineError("authentication", "Decision model authentication failed.", status_code=status_code, reason="authentication")
    if status_code == 429:
        return EngineError("rate_limit", "Decision model rate limit exceeded.", status_code=status_code, reason="rate_limit")
    if 400 <= status_code < 500:
        return EngineError("invalid_request", "Decision model rejected the request.", status_code=status_code, reason="client_error")
    return EngineError("server_error", "Decision model service failed.", status_code=status_code, reason="server_error")


def _as_unit_probability(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        return None
    return numeric


def _parse_noul_probability(raw: dict[str, Any], name: str) -> float:
    probs = raw.get("probabilities")
    if isinstance(probs, dict):
        for positive_key in ("yes", "true", "Yes", "True", "1"):
            if positive_key in probs:
                prob = _as_unit_probability(probs[positive_key])
                if prob is not None:
                    return prob
    for key in ("probability", "prob"):
        if key in raw:
            prob = _as_unit_probability(raw[key])
            if prob is not None:
                return prob
    confidence = _as_unit_probability(raw.get("confidence"))
    choice = raw.get("choice", raw.get("answer"))
    if confidence is not None:
        if choice is True or (isinstance(choice, str) and choice.strip().casefold() in {"yes", "true"}):
            return confidence
        if choice is False or (isinstance(choice, str) and choice.strip().casefold() in {"no", "false"}):
            return 1.0 - confidence
    raise EngineError("malformed_response", f"Decision model noul answer '{name}' has invalid probability.", reason="malformed_response")


def _parse_choice_answer(raw: dict[str, Any], question: ChoiceQuestion, name: str) -> tuple[str, float, dict[str, float]]:
    choice = raw.get("choice")
    allowed = {key.strip() for key in question.choices}
    if not isinstance(choice, str) or choice not in allowed:
        raise EngineError("malformed_response", f"Decision model choice answer '{name}' is not an allowed option.", reason="malformed_response")
    raw_probs = raw.get("probabilities")
    parsed_probs: dict[str, float] = {}
    if isinstance(raw_probs, dict):
        for key, value in raw_probs.items():
            if not isinstance(key, str):
                continue
            prob = _as_unit_probability(value)
            if prob is not None:
                parsed_probs[key] = prob
    confidence = _as_unit_probability(raw.get("confidence"))
    if confidence is None:
        confidence = parsed_probs.get(choice)
    if confidence is None:
        raise EngineError("malformed_response", f"Decision model choice answer '{name}' is missing confidence.", reason="malformed_response")
    return choice, confidence, parsed_probs


def _parse_usage(raw: object) -> DecisionUsage | None:
    if not isinstance(raw, dict):
        return None
    input_tokens = raw.get("input_tokens")
    output_tokens = raw.get("output_tokens")
    total_tokens = raw.get("total_tokens")
    if (
        isinstance(input_tokens, bool)
        or isinstance(output_tokens, bool)
        or isinstance(total_tokens, bool)
        or not isinstance(input_tokens, int)
        or not isinstance(output_tokens, int)
        or not isinstance(total_tokens, int)
        or input_tokens < 0
        or output_tokens < 0
        or total_tokens < 0
    ):
        return None
    return DecisionUsage(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens)
