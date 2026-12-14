# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import re
from typing import Any
from urllib.parse import unquote

from fsq_agent.core import RuntimeSecretStore
from fsq_agent.models import WindowsLocator

DECISION_SUBGOAL_TOOL_NAME = "run_ui_subgoal"
STATE_CHECKS = ("enabled", "visible", "focused", "selected", "checked")
STATE_FLAGS = (*STATE_CHECKS, "optional")
ABSENCE_LOCATOR_FIELDS = tuple(field for field in WindowsLocator.model_fields if field != "index")
_EVIDENCE_TEXT_LIMIT = 256
_JSON_INSPECTION_LIMIT = 16_384
_JSON_INSPECTION_DEPTH = 16
_JSON_INSPECTION_WORK = 65_536
_MARKUP = re.compile(r"<(?:[!?]|/?[a-zA-Z_][\w.:-]*(?:\s|/?>))")
_SENSITIVE_MARKER = re.compile(r'\\?"sensitive\\?"\s*:\s*true')
_JSON_FRAGMENT_START = re.compile(r'\{(?=\s*["}])|\[(?=\s*(?:["{\[\]0-9-]|true\b|false\b|null\b))|"')


class _UnsafeEvidenceError(ValueError):
    pass


def _inspect_serialization(value: str, secrets: set[str]) -> bool:
    """Raise for unsafe fragments; report whether the whole value was inspected as JSON."""
    # Keep every member for inspection; tuples distinguish objects from arrays.
    decoder = json.JSONDecoder(object_pairs_hook=tuple)
    remaining = _JSON_INSPECTION_WORK

    def charge(amount: int, depth: int) -> None:
        nonlocal remaining
        remaining -= amount
        if remaining < 0 or depth > _JSON_INSPECTION_DEPTH:
            raise _UnsafeEvidenceError

    def inspect(node: object, depth: int) -> None:
        charge(1, depth)
        if isinstance(node, tuple):
            for key, item in node:
                label = unquote(key).strip().rstrip(":=").rstrip()
                if (key == "sensitive" and item is True) or RuntimeSecretStore.is_credential_key(label):
                    raise _UnsafeEvidenceError
                inspect(key, depth + 1)
                inspect(item, depth + 1)
        elif isinstance(node, list):
            for item in node:
                inspect(item, depth + 1)
        elif isinstance(node, str):
            if _MARKUP.search(node) or _SENSITIVE_MARKER.search(node) or any(secret in node for secret in secrets):
                raise _UnsafeEvidenceError
            if not scan(node, depth) and RuntimeSecretStore.redact_text(node, secrets) != node:
                raise _UnsafeEvidenceError

    def scan(text: str, depth: int) -> bool:
        charge(len(text), depth)
        cursor = 0
        while match := _JSON_FRAGMENT_START.search(text, cursor):
            start = match.start()
            # Charge a conservative upper bound for raw_decode, including failed attempts.
            charge(len(text) - start, depth)
            try:
                decoded, end = decoder.raw_decode(text, start)
            except json.JSONDecodeError:
                # Ordinary keyboard text such as "{TAB}" does not match the
                # candidate pattern; unparseable object/array candidates are unsafe.
                if match[0] != '"':
                    raise _UnsafeEvidenceError from None
                cursor = start + 1
                continue
            inspect(decoded, depth + 1)
            if not text[:start].strip(" \t\r\n") and not text[end:].strip(" \t\r\n"):
                return True
            # A quote in prose can consume the opening brace of a fragment
            # without consuming the fragment itself. Check such overlaps.
            cursor = start + 1 if isinstance(decoded, str) and any(opener in decoded for opener in ("{", "[")) else end
        return False

    return scan(value, 0)


def _evidence_text(value: str, secrets: tuple[str, ...]) -> str:
    if len(value) > _JSON_INSPECTION_LIMIT or _MARKUP.search(value) or _SENSITIVE_MARKER.search(value):
        return "[redacted]"
    # Also handle literals that contain an escaped spelling, not just JSON envelopes.
    escaped = {json.dumps(secret, ensure_ascii=ascii_only)[1:-1] for secret in secrets for ascii_only in (True, False)}
    spellings = escaped.union(secrets)
    try:
        whole_json = _inspect_serialization(value, spellings)
    except (ValueError, RecursionError):
        return "[redacted]"
    # Only literal secret spellings can bypass decoded inspection via JSON syntax.
    safe = value
    if whole_json:
        for secret in sorted((secret for secret in spellings if secret), key=len, reverse=True):
            safe = safe.replace(secret, "***")
    else:
        safe = RuntimeSecretStore.redact_text(value, spellings)
    return safe if len(safe) <= _EVIDENCE_TEXT_LIMIT else f"{safe[:_EVIDENCE_TEXT_LIMIT]}..."


def _evidence_fields(source: object, strings: tuple[str, ...], booleans: tuple[str, ...], secrets: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return {}
    return {
        **{key: _evidence_text(source[key], secrets) for key in strings if isinstance(source.get(key), str)},
        **{key: source[key] for key in booleans if type(source.get(key)) is bool},
    }


def predicate_evidence(params: object, secrets: tuple[str, ...]) -> dict[str, Any]:
    result = _evidence_fields(params, (), STATE_FLAGS, secrets)
    if isinstance(params, dict):
        text = _evidence_fields(params.get("text"), ("attribute", "equals", "contains"), (), secrets)
        if text:
            result["text"] = text
    return result


def _observation_values(source: dict[str, Any], keys: tuple[str, ...], secrets: tuple[str, ...]) -> dict[str, Any]:
    result = {}
    for key in keys:
        if key not in source:
            continue
        value = source[key]
        if type(value) not in (str, bool, type(None)):
            continue
        if value is not None and source.get("sensitive") is True:
            result[key] = "***"
        else:
            result[key] = _evidence_text(value, secrets) if isinstance(value, str) else value
    return result


def observation_evidence(output: object, secrets: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(output, dict):
        return {}
    sensitive = output.get("sensitive") is True
    result = _evidence_fields(
        output,
        () if sensitive else ("field", "attribute", "operator", "state", "reason"),
        ("matched", "optional") if sensitive else ("matched", "optional", *STATE_CHECKS),
        secrets,
    )
    result.update(_observation_values(output, ("actual", "expected", "title", "value"), secrets))
    text = output.get("text")
    if isinstance(text, dict) and not sensitive:
        text_result = _evidence_fields(text, ("attribute", "operator"), (), secrets) if text.get("sensitive") is not True else {}
        text_result.update(_observation_values(text, ("actual", "expected"), secrets))
        if text_result:
            result["text"] = text_result
    return result


def absence_match_counts(metadata: object) -> dict[str, int]:
    if not isinstance(metadata, dict):
        return {}
    return {key: metadata[key] for key in ("match_count", "visible_match_count") if type(metadata.get(key)) is int and metadata[key] >= 0}


def project_subgoal_completion(output: dict[str, Any], secrets: tuple[str, ...]) -> dict[str, Any]:
    """Keep ordered evidence, not the recovery snapshot or arbitrary callback fields."""
    summary = _evidence_fields(output, ("status", "reason"), (), secrets)
    for key in ("failed_step_index", "remaining_steps_count"):
        if key in output and (output[key] is None or type(output[key]) is int):
            summary[key] = output[key]
    steps = output.get("steps_executed")
    if isinstance(steps, list):
        summary["steps_executed"] = []
        for step in steps:
            record = _evidence_fields(step, ("operation", "action_name", "target", "status", "failure_category"), (), secrets)
            summary["steps_executed"].append(record)
            if not isinstance(step, dict):
                continue
            if type(step.get("step_index")) is int:
                record["step_index"] = step["step_index"]
            locator = step.get("locator")
            projected_locator = _evidence_fields(locator, ABSENCE_LOCATOR_FIELDS, (), secrets)
            if isinstance(locator, dict) and type(locator.get("index")) is int:
                projected_locator["index"] = locator["index"]
            if projected_locator:
                record["locator"] = projected_locator
            if isinstance(step.get("predicate"), dict):
                record["predicate"] = predicate_evidence(step["predicate"], secrets)
            observed = observation_evidence(step.get("observed"), secrets)
            if step.get("action_name") == "assert_not_visible":
                observed.update(absence_match_counts(step.get("observed")))
            if observed:
                record["observed"] = observed
    return summary
