# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_MAX_CANDIDATES = 200

_LAYOUT_CONTAINER_TYPES = frozenset({"Pane", "Group", "Custom", "Window"})
_EDITABLE_CONTROL_TYPES = frozenset({"Edit", "ComboBox", "Document", "RichEdit", "TextBox"})
_PRIMARY_INTERACTIVE_TYPES = frozenset({"Button", "MenuItem", "TabItem", "Hyperlink", "CheckBox", "RadioButton", "ListItem", "TreeItem", "SplitButton"})
_SCROLLABLE_CONTROL_TYPES = frozenset({"Document", "Pane", "List", "Tree", "DataGrid", "Table", "Window"})
_NON_CLICKABLE_TYPES = frozenset({"ScrollBar", "Separator", "Thumb", "TitleBar", "ToolTip"})
_DECORATIVE_TYPES = frozenset({"Text", "Image", "ScrollBar", "Separator", "Thumb", "TitleBar", "ToolTip"})
_TRANSIENT_ID_RE = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,}|\d{6,})$",
    flags=re.IGNORECASE,
)
_POSITIONAL_ID_RE = re.compile(
    r"^(?:list-item|tree-?item|item|row|cell|option|tab)[-_]?\d+$",
    flags=re.IGNORECASE,
)
_VOLATILE_TITLE_SPLIT_RE = re.compile(
    r"\s+(?:-|\u2013|\u2014|\|)\s+(?:Memory usage\b.*|\d+(?:\.\d+)?\s*(?:KB|MB|GB|TB|%|ms|s)\b.*|\d{1,2}:\d{2}(?::\d{2})?(?:[\s\u00a0\u202f]*[AP]M)?\b.*)$",
    flags=re.IGNORECASE,
)
_INLINE_VOLATILE_TOKEN_RE = re.compile(
    r"(?:"
    r"\b\d{1,2}:\d{2}(?::\d{2})?(?:[\s\u00a0\u202f]*[AP]M)?\b"
    r"|\b(?:Today|Yesterday|\d+\s+(?:sec|second|min|minute|hour|day)s?\s+ago)\b"
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}\b"
    r"|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    r"|(?:[?&][A-Za-z0-9_.-]+=[^\s,)]*)+"
    r"|\b\d+(?:\.\d+)?\s*(?:(?:KB|MB|GB|TB)\b|%)"
    r")",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class DecisionCandidate:
    idx: int
    control_type: str
    title: str | None
    automation_id: str | None
    description: str
    clickable: bool = True
    editable: bool = False
    scrollable: bool = False
    value: str | None = None
    states: tuple[str, ...] = ()
    class_name: str | None = None
    parent: str | None = None


@dataclass(frozen=True)
class CandidateExtractionResult:
    candidates: tuple[DecisionCandidate, ...]
    too_many_candidates: bool = False
    total_found: int = 0
    pruned: bool = False


def _candidate_priority_tier(candidate: DecisionCandidate) -> int:
    if candidate.editable:
        return 0
    has_identity = bool(candidate.title or candidate.automation_id)
    if candidate.control_type in _PRIMARY_INTERACTIVE_TYPES and has_identity:
        return 1
    if (candidate.clickable or candidate.scrollable) and has_identity and candidate.control_type not in _DECORATIVE_TYPES:
        return 2
    if candidate.control_type not in _DECORATIVE_TYPES:
        return 3
    return 4


def extract_candidates(
    xml: str,
    *,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    prune_overflow: bool = True,
) -> CandidateExtractionResult:
    """Extract interactive/named Windows UI candidates from a ui_snapshot XML string."""
    root = _parse_xml(xml)
    parent_map = _build_parent_map(root)
    eligible = _eligible_elements(root)
    total = len(eligible)
    if max_candidates >= 0 and total > max_candidates and not prune_overflow:
        return CandidateExtractionResult(candidates=(), too_many_candidates=True, total_found=total, pruned=False)

    candidates: list[DecisionCandidate] = []
    for idx, elem in enumerate(eligible):
        title = _attr(elem, "title")
        automation_id = _attr(elem, "automation_id")
        class_name = _attr(elem, "class_name")
        parent_label = _nearest_parent_label(elem, parent_map)
        description = _format_candidate_description(elem, parent_map)
        is_secure = _attr(elem, "_secure") == "true"
        raw_val = None if is_secure else _attr(elem, "value")
        value = raw_val[:80] if raw_val else None
        states: list[str] = []
        if _attr(elem, "checked") == "true":
            states.append("checked")
        if _attr(elem, "selected") == "true":
            states.append("selected")
        if _attr(elem, "focused") == "true":
            states.append("focused")
        if _attr(elem, "enabled") == "false":
            states.append("disabled")
        control_type = elem.tag
        clickable = control_type not in _NON_CLICKABLE_TYPES and "disabled" not in states
        editable = control_type in _EDITABLE_CONTROL_TYPES and "disabled" not in states
        scrollable = control_type in _SCROLLABLE_CONTROL_TYPES
        candidates.append(
            DecisionCandidate(
                idx=idx,
                control_type=control_type,
                title=title,
                automation_id=automation_id,
                description=description,
                clickable=clickable,
                editable=editable,
                scrollable=scrollable,
                value=value,
                states=tuple(states),
                class_name=class_name,
                parent=parent_label,
            )
        )
    if max_candidates >= 0 and total > max_candidates:
        tiered = [(_candidate_priority_tier(cand), cand) for cand in candidates]
        high_priority_count = sum(1 for tier, _ in tiered if tier <= 1)
        if high_priority_count > max_candidates * 2:
            return CandidateExtractionResult(candidates=(), too_many_candidates=True, total_found=total, pruned=False)
        tiered.sort(key=lambda pair: (pair[0], pair[1].idx))
        retained = sorted((cand for _, cand in tiered[:max_candidates]), key=lambda cand: cand.idx)
        return CandidateExtractionResult(candidates=tuple(retained), too_many_candidates=False, total_found=total, pruned=True)
    return CandidateExtractionResult(candidates=tuple(candidates), too_many_candidates=False, total_found=total, pruned=False)


def snapshot_fingerprint(candidates: Sequence[DecisionCandidate]) -> str:
    """Compute a deterministic SHA-256 fingerprint over normalized candidate signatures for stall detection."""
    digest = hashlib.sha256()
    for item in candidates:
        sig = f"{item.control_type}|{item.title or ''}|{item.automation_id or ''}|{item.value or ''}|{','.join(item.states)}\n"
        digest.update(sig.encode("utf-8"))
    return digest.hexdigest()


def format_compact_decision_state(
    *,
    subgoal: str,
    candidates: Sequence[DecisionCandidate],
    recent_actions: Sequence[dict[str, Any]],
    text_inputs: Sequence[str] = (),
    keys: Sequence[str] = (),
) -> str:
    """Build a compact JSON state payload for /v1/systemone without raw XML."""
    type_title_counts: dict[tuple[str, str | None], int] = {}
    for item in candidates:
        key = (item.control_type, item.title)
        type_title_counts[key] = type_title_counts.get(key, 0) + 1

    elements: list[dict[str, Any]] = []
    for item in candidates:
        entry: dict[str, Any] = {"idx": item.idx, "type": item.control_type}
        if item.title:
            entry["title"] = item.title[:80]
        needs_context = (not item.title) or type_title_counts[(item.control_type, item.title)] > 1
        if needs_context and item.class_name:
            entry["class"] = item.class_name[:60]
        if needs_context and item.parent:
            entry["parent"] = item.parent[:80]
        if item.value:
            entry["value"] = item.value
        if item.states:
            entry["states"] = list(item.states)
        ops: list[str] = []
        if item.clickable:
            ops.append("CLICK")
        if item.editable:
            ops.append("TYPE_TEXT")
        if ops:
            entry["ops"] = ops
        elements.append(entry)
    payload: dict[str, Any] = {
        "goal": subgoal,
        "elements": elements,
        "recent_actions": list(recent_actions[-8:]),
    }
    if text_inputs:
        payload["text_inputs"] = {str(i): val for i, val in enumerate(text_inputs)}
    if keys:
        payload["keys"] = {str(i): val for i, val in enumerate(keys)}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def compile_stable_locator(xml: str, idx: int) -> dict[str, Any] | None:
    """Compile a deterministic, uniquely matching WindowsLocator dict for candidate idx."""
    if idx < 0:
        return None
    try:
        root = _parse_xml(xml)
    except ValueError:
        return None
    parent_map = _build_parent_map(root)
    eligible = _eligible_elements(root)
    if idx >= len(eligible):
        return None
    target = eligible[idx]

    control_type = target.tag.strip() if isinstance(target.tag, str) else ""
    if not control_type:
        return None
    title = _attr(target, "title")
    automation_id = _attr(target, "automation_id")
    non_transient_aid = automation_id if automation_id and not _TRANSIENT_ID_RE.match(automation_id) else None
    positional_automation_id = non_transient_aid if non_transient_aid and _POSITIONAL_ID_RE.match(non_transient_aid) else None
    stable_automation_id = non_transient_aid if non_transient_aid and positional_automation_id is None else None

    title_constraint = _title_locator_fields(title)

    # Priority 1: non-positional stable automation_id + control_type first for all control types.
    if stable_automation_id:
        by_id: dict[str, Any] = {"control_type": control_type, "automation_id": stable_automation_id}
        if _count_matches(root, parent_map, by_id) == 1:
            return by_id
        if title_constraint:
            by_id_and_title = {**by_id, **title_constraint}
            if _count_matches(root, parent_map, by_id_and_title) == 1:
                return by_id_and_title

    # Priority 2: control_type + title (with volatile suffixes/tokens normalized to title_re)
    if title_constraint:
        loc = {"control_type": control_type, **title_constraint}
        if _count_matches(root, parent_map, loc) == 1:
            return loc

    # Priority 3: nearest uniquely-matching non-root named ancestor constraint
    parent_fields = _nearest_named_ancestor_fields(target, parent_map, root)
    if parent_fields:
        base_variants: list[dict[str, Any]] = []
        if stable_automation_id:
            base_variants.append({"control_type": control_type, "automation_id": stable_automation_id, **parent_fields})
        if title_constraint:
            base_variants.append({"control_type": control_type, **title_constraint, **parent_fields})
        if stable_automation_id and title_constraint:
            base_variants.append({"control_type": control_type, "automation_id": stable_automation_id, **title_constraint, **parent_fields})
        for variant in base_variants:
            if _count_matches(root, parent_map, variant) == 1:
                return variant

    # Priority 3b: positional automation_id fallback only when Priorities 1-3 fail
    if positional_automation_id:
        pos_variants: list[dict[str, Any]] = [
            {"control_type": control_type, "automation_id": positional_automation_id},
        ]
        if title_constraint:
            pos_variants.append({"control_type": control_type, "automation_id": positional_automation_id, **title_constraint})
        if parent_fields:
            pos_variants.append({"control_type": control_type, "automation_id": positional_automation_id, **parent_fields})
        if title_constraint and parent_fields:
            pos_variants.append({"control_type": control_type, "automation_id": positional_automation_id, **title_constraint, **parent_fields})
        for variant in pos_variants:
            if _count_matches(root, parent_map, variant) == 1:
                return variant

    # Priority 4: 1-based index disambiguation on the tightest identifying locator
    tightest: dict[str, Any] = {"control_type": control_type}
    if stable_automation_id:
        tightest["automation_id"] = stable_automation_id
    if title_constraint:
        tightest.update(title_constraint)
    if parent_fields:
        tightest.update(parent_fields)

    if len(tightest) == 1 and not title and not stable_automation_id:
        return None

    matches = _find_matches(root, parent_map, tightest)
    for position, candidate in enumerate(matches, start=1):
        if candidate is target:
            return {**tightest, "index": position}
    return None


def _parse_xml(xml: str) -> ET.Element:
    if not isinstance(xml, str) or not xml.strip():
        raise ValueError("Windows ui_snapshot XML must be a non-empty string.")
    try:
        return ET.fromstring(xml)  # noqa: S314 - parses local FSQ-generated Windows ui_snapshot XML only.
    except ET.ParseError as exc:
        raise ValueError("Windows ui_snapshot XML is malformed.") from exc


def _build_parent_map(root: ET.Element) -> dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def _attr(elem: ET.Element, name: str) -> str | None:
    value = elem.attrib.get(name)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _is_eligible_element(elem: ET.Element) -> bool:
    title = _attr(elem, "title")
    automation_id = _attr(elem, "automation_id")
    return not (elem.tag in _LAYOUT_CONTAINER_TYPES and title is None and automation_id is None)


def _descendants(scope: ET.Element) -> list[ET.Element]:
    result: list[ET.Element] = []
    for child in scope:
        result.extend(child.iter())
    return result


def _eligible_elements(root: ET.Element) -> list[ET.Element]:
    return [elem for elem in _descendants(root) if _is_eligible_element(elem)]


def _title_locator_fields(title: str | None) -> dict[str, str]:
    if not title:
        return {}
    has_volatile_suffix = False
    working = title
    suffix_match = _VOLATILE_TITLE_SPLIT_RE.search(working)
    if suffix_match is not None:
        static_prefix = working[: suffix_match.start()].strip()
        if static_prefix:
            working = static_prefix
            has_volatile_suffix = True

    inline_matches = list(_INLINE_VOLATILE_TOKEN_RE.finditer(working))
    if not inline_matches:
        if has_volatile_suffix:
            pattern = f"^{re.escape(working)}"
            if re.search(pattern, title) is not None:
                return {"title_re": pattern}
        return {"title": title}

    raw_segments: list[str] = []
    cursor = 0
    for match in inline_matches:
        raw_segments.append(working[cursor : match.start()])
        cursor = match.end()
    raw_segments.append(working[cursor:])

    starts_volatile = not raw_segments[0].strip(" \t\u00a0\u202f,;:-\u2013\u2014|")
    ends_volatile = not raw_segments[-1].strip(" \t\u00a0\u202f,;:-\u2013\u2014|")
    cleaned: list[str] = []
    for idx, seg in enumerate(raw_segments):
        piece = seg
        if idx > 0:
            piece = piece.lstrip(" \t\u00a0\u202f,;:-\u2013\u2014|")
        if idx < len(raw_segments) - 1:
            piece = piece.rstrip(" \t\u00a0\u202f")
        if piece:
            cleaned.append(piece)

    if not cleaned:
        return {"title": title}

    body = ".*".join(re.escape(part) for part in cleaned)
    if starts_volatile:
        body = f".*{body}"
    if ends_volatile and not has_volatile_suffix:
        body = f"{body}.*"
    pattern = f"^{body}" if has_volatile_suffix else f"^{body}$"
    if re.search(pattern, title) is not None:
        return {"title_re": pattern}
    return {"title": title}


def _nearest_named_ancestor_fields(elem: ET.Element, parent_map: dict[ET.Element, ET.Element], root: ET.Element) -> dict[str, str]:
    current = parent_map.get(elem)
    while current is not None and current is not root:
        parent_title = _attr(current, "title")
        parent_aid = _attr(current, "automation_id")
        stable_parent_aid = parent_aid if parent_aid and not _TRANSIENT_ID_RE.match(parent_aid) and not _POSITIONAL_ID_RE.match(parent_aid) else None
        if parent_title or stable_parent_aid:
            fields: dict[str, str] = {"parent_control_type": current.tag}
            if stable_parent_aid:
                fields["parent_automation_id"] = stable_parent_aid
            if parent_title:
                parent_title_fields = _title_locator_fields(parent_title)
                if "title_re" in parent_title_fields:
                    fields["parent_title_re"] = parent_title_fields["title_re"]
                elif "title" in parent_title_fields:
                    fields["parent_title"] = parent_title_fields["title"]
            if len(_matching_parents(root, fields)) == 1:
                return fields
        current = parent_map.get(current)
    return {}


def _nearest_parent_label(elem: ET.Element, parent_map: dict[ET.Element, ET.Element]) -> str | None:
    ancestor = parent_map.get(elem)
    while ancestor is not None:
        ancestor_title = _attr(ancestor, "title")
        if ancestor_title:
            return f"{ancestor.tag} '{_clip(ancestor_title, 40)}'"
        ancestor_aid = _attr(ancestor, "automation_id")
        if ancestor_aid and not _TRANSIENT_ID_RE.match(ancestor_aid):
            return f"{ancestor.tag}#{_clip(ancestor_aid, 40)}"
        ancestor = parent_map.get(ancestor)
    return None


def _format_candidate_description(elem: ET.Element, parent_map: dict[ET.Element, ET.Element]) -> str:
    parts: list[str] = [elem.tag]
    title = _attr(elem, "title")
    automation_id = _attr(elem, "automation_id")
    class_name = _attr(elem, "class_name")
    if title:
        parts.append(f"title='{_clip(title, 60)}'")
    elif class_name:
        parts.append(f"class='{_clip(class_name, 40)}'")
    if automation_id:
        parts.append(f"aid='{_clip(automation_id, 40)}'")
    parent_label = _nearest_parent_label(elem, parent_map)
    if parent_label:
        parts.append(f"in {parent_label}")
    return " ".join(parts)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: limit - 1]}…"


def _matches_target_fields(elem: ET.Element, locator: dict[str, Any]) -> bool:
    control_type = locator.get("control_type")
    if control_type is not None and elem.tag != control_type:
        return False
    automation_id = locator.get("automation_id")
    if automation_id is not None and _attr(elem, "automation_id") != automation_id:
        return False
    class_name = locator.get("class_name")
    if class_name is not None and _attr(elem, "class_name") != class_name:
        return False
    title = locator.get("title")
    if title is not None and _attr(elem, "title") != title:
        return False
    title_re = locator.get("title_re")
    if title_re is not None:
        elem_title = _attr(elem, "title")
        if elem_title is None or re.search(title_re, elem_title) is None:
            return False
    return True


def _matches_parent_fields(elem: ET.Element, locator: dict[str, Any]) -> bool:
    parent_type = locator.get("parent_control_type")
    if parent_type is not None and elem.tag != parent_type:
        return False
    parent_aid = locator.get("parent_automation_id")
    if parent_aid is not None and _attr(elem, "automation_id") != parent_aid:
        return False
    parent_title = locator.get("parent_title")
    if parent_title is not None and _attr(elem, "title") != parent_title:
        return False
    parent_title_re = locator.get("parent_title_re")
    if parent_title_re is not None:
        cur_title = _attr(elem, "title")
        if cur_title is None or re.search(parent_title_re, cur_title) is None:
            return False
    return True


def _matching_parents(root: ET.Element, locator: dict[str, Any]) -> list[ET.Element]:
    return [elem for elem in _descendants(root) if _matches_parent_fields(elem, locator)]


def _find_matches(root: ET.Element, parent_map: dict[ET.Element, ET.Element], locator: dict[str, Any]) -> list[ET.Element]:
    del parent_map
    has_parent_constraints = any(key in locator for key in ("parent_control_type", "parent_title", "parent_title_re", "parent_automation_id"))
    if has_parent_constraints:
        parents = _matching_parents(root, locator)
        if len(parents) != 1:
            return []
        scope = parents[0]
    else:
        scope = root
    return [elem for elem in _descendants(scope) if _matches_target_fields(elem, locator)]


def _count_matches(root: ET.Element, parent_map: dict[ET.Element, ET.Element], locator: dict[str, Any]) -> int:
    return len(_find_matches(root, parent_map, locator))
