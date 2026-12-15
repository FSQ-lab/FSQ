# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import unquote

from fsq_agent.core import RuntimeSecretStore
from fsq_agent.models import WindowsLocator

DECISION_SUBGOAL_TOOL_NAME = "run_ui_subgoal"
STATE_CHECKS = ("enabled", "visible", "focused", "selected", "checked")
STATE_FLAGS = (*STATE_CHECKS, "optional")
ABSENCE_LOCATOR_FIELDS = tuple(field for field in WindowsLocator.model_fields if field != "index")
_EVIDENCE_TEXT_LIMIT = 256
_CONTEXT_TITLE_LIMIT = 80
_LAYOUT_CONTAINER_TYPES = frozenset({"Pane", "Group", "Custom", "Window"})
_POSITIONAL_CONTAINER_TYPES = frozenset({"List", "Menu", "Tree", "Tab", "DataGrid", "Table"})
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


def _evidence_text(value: str, secrets: tuple[str, ...], *, limit: int = _EVIDENCE_TEXT_LIMIT) -> str:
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
    return safe if len(safe) <= limit else f"{safe[:limit]}..."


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
        () if sensitive else ("field", "attribute", "operator", "state", "reason", "search_scope"),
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


def _parse_snapshot_xml(xml: str) -> ET.Element | None:
    if not isinstance(xml, str) or not xml.strip():
        return None
    try:
        return ET.fromstring(xml)  # noqa: S314 - parses local FSQ-generated Windows ui_snapshot XML only.
    except ET.ParseError:
        return None


def _xml_attr(elem: ET.Element, name: str) -> str | None:
    value = elem.attrib.get(name)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _xml_descendants(scope: ET.Element) -> list[ET.Element]:
    result: list[ET.Element] = []
    for child in scope:
        result.extend(child.iter())
    return result


def _is_eligible_xml_element(elem: ET.Element) -> bool:
    return not (elem.tag in _LAYOUT_CONTAINER_TYPES and _xml_attr(elem, "title") is None and _xml_attr(elem, "automation_id") is None)


def extract_sibling_position(xml: str, idx: int) -> dict[str, Any] | None:
    """Return 1-based sibling position metadata for candidate idx inside its container."""
    if idx < 0:
        return None
    root = _parse_snapshot_xml(xml)
    if root is None:
        return None
    parent_map = {child: parent for parent in root.iter() for child in parent}
    eligible = [elem for elem in _xml_descendants(root) if _is_eligible_xml_element(elem)]
    if idx >= len(eligible):
        return None
    target = eligible[idx]
    control_type = target.tag.strip() if isinstance(target.tag, str) else ""
    if not control_type:
        return None

    immediate = parent_map.get(target)
    if immediate is None:
        return None

    container: ET.Element | None = None
    direct_same_type = [child for child in immediate if child.tag == control_type]
    if immediate.tag in _POSITIONAL_CONTAINER_TYPES or len(direct_same_type) > 1:
        container = immediate
    else:
        ancestor = parent_map.get(immediate)
        while ancestor is not None:
            if ancestor.tag in _POSITIONAL_CONTAINER_TYPES:
                container = ancestor
                break
            ancestor = parent_map.get(ancestor)

    if container is None:
        return None

    siblings = [child for child in container if child.tag == control_type] if target in list(container) else [desc for desc in _xml_descendants(container) if desc.tag == control_type]
    total = len(siblings)
    if total == 0:
        return None
    if container.tag not in _POSITIONAL_CONTAINER_TYPES and total <= 1:
        return None

    for position, sibling in enumerate(siblings, start=1):
        if sibling is target:
            result: dict[str, Any] = {
                "index": position,
                "total": total,
                "parent_type": container.tag,
            }
            parent_title = _xml_attr(container, "title")
            if parent_title:
                result["parent_title"] = parent_title
            return result
    return None


def extract_window_context(xml: str) -> dict[str, Any] | None:
    """Return compact tab-strip context from TabItem elements in a ui_snapshot XML."""
    root = _parse_snapshot_xml(xml)
    if root is None:
        return None
    tabs = [elem for elem in _xml_descendants(root) if elem.tag == "TabItem"]
    if not tabs:
        return None
    selected_index: int | None = None
    selected_title: str | None = None
    for position, tab in enumerate(tabs, start=1):
        if _xml_attr(tab, "selected") == "true":
            selected_index = position
            selected_title = _xml_attr(tab, "title")
            break
    return {
        "tab_count": len(tabs),
        "selected_tab_index": selected_index,
        "selected_tab_title": selected_title,
    }


def sibling_position_evidence(source: object, secrets: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("index", "total"):
        value = source.get(key)
        if type(value) is int and value >= 1:
            result[key] = value
    if isinstance(source.get("parent_type"), str):
        result["parent_type"] = _evidence_text(source["parent_type"], secrets)
    if isinstance(source.get("parent_title"), str):
        result["parent_title"] = _evidence_text(source["parent_title"], secrets, limit=_CONTEXT_TITLE_LIMIT)
    return result


def window_context_evidence(source: object, secrets: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(source, dict):
        return {}
    result: dict[str, Any] = {}
    tab_count = source.get("tab_count")
    if type(tab_count) is int and tab_count >= 0:
        result["tab_count"] = tab_count
    if "selected_tab_index" in source:
        sel_idx = source.get("selected_tab_index")
        if sel_idx is None or (type(sel_idx) is int and sel_idx >= 1):
            result["selected_tab_index"] = sel_idx
    if "selected_tab_title" in source:
        sel_title = source.get("selected_tab_title")
        if sel_title is None:
            result["selected_tab_title"] = None
        elif isinstance(sel_title, str):
            result["selected_tab_title"] = _evidence_text(sel_title, secrets, limit=_CONTEXT_TITLE_LIMIT)
    return result


def extra_args_evidence(source: object, secrets: tuple[str, ...]) -> list[str]:
    if not isinstance(source, list):
        return []
    return [_evidence_text(item, secrets) for item in source if isinstance(item, str)]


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
            sibling_position = sibling_position_evidence(step.get("sibling_position"), secrets)
            if sibling_position:
                record["sibling_position"] = sibling_position
            window_context = window_context_evidence(step.get("window_context"), secrets)
            if window_context:
                record["window_context"] = window_context
            extra_args = extra_args_evidence(step.get("extra_args"), secrets)
            if extra_args:
                record["extra_args"] = extra_args
    return summary
