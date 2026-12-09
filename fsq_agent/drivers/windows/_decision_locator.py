# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_CANDIDATES = 200

_LAYOUT_CONTAINER_TYPES = frozenset({"Pane", "Group", "Custom", "Window"})
_TRANSIENT_ID_RE = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,}|\d{6,})$",
    flags=re.IGNORECASE,
)
_VOLATILE_TITLE_SPLIT_RE = re.compile(
    r"\s+(?:-|\u2013|\u2014|\|)\s+(?:Memory usage\b.*|\d+(?:\.\d+)?\s*(?:KB|MB|GB|TB|%|ms|s)\b.*|\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?\b.*)$",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class DecisionCandidate:
    idx: int
    control_type: str
    title: str | None
    automation_id: str | None
    description: str


@dataclass(frozen=True)
class CandidateExtractionResult:
    candidates: tuple[DecisionCandidate, ...]
    too_many_candidates: bool = False
    total_found: int = 0


def extract_candidates(xml: str, *, max_candidates: int = DEFAULT_MAX_CANDIDATES) -> CandidateExtractionResult:
    """Extract interactive/named Windows UI candidates from a ui_snapshot XML string."""
    root = _parse_xml(xml)
    parent_map = _build_parent_map(root)
    eligible = _eligible_elements(root)
    total = len(eligible)
    if max_candidates >= 0 and total > max_candidates:
        return CandidateExtractionResult(candidates=(), too_many_candidates=True, total_found=total)

    candidates: list[DecisionCandidate] = []
    for idx, elem in enumerate(eligible):
        title = _attr(elem, "title")
        automation_id = _attr(elem, "automation_id")
        description = _format_candidate_description(elem, parent_map)
        candidates.append(
            DecisionCandidate(
                idx=idx,
                control_type=elem.tag,
                title=title,
                automation_id=automation_id,
                description=description,
            )
        )
    return CandidateExtractionResult(candidates=tuple(candidates), too_many_candidates=False, total_found=total)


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
    stable_automation_id = automation_id if automation_id and not _TRANSIENT_ID_RE.match(automation_id) else None

    # Priority 1: stable automation_id + control_type
    if stable_automation_id:
        loc: dict[str, Any] = {"control_type": control_type, "automation_id": stable_automation_id}
        if _count_matches(root, parent_map, loc) == 1:
            return loc

    # Priority 2: control_type + title (with volatile suffix degraded to title_re)
    title_constraint = _title_locator_fields(title)
    if title_constraint:
        loc = {"control_type": control_type, **title_constraint}
        if _count_matches(root, parent_map, loc) == 1:
            return loc

    # Priority 2b: combined stable automation_id + title + control_type
    if stable_automation_id and title_constraint:
        loc = {"control_type": control_type, "automation_id": stable_automation_id, **title_constraint}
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
    match = _VOLATILE_TITLE_SPLIT_RE.search(title)
    if match is not None:
        static_prefix = title[: match.start()].strip()
        if static_prefix:
            return {"title_re": f"^{re.escape(static_prefix)}"}
    return {"title": title}


def _nearest_named_ancestor_fields(elem: ET.Element, parent_map: dict[ET.Element, ET.Element], root: ET.Element) -> dict[str, str]:
    current = parent_map.get(elem)
    while current is not None and current is not root:
        parent_title = _attr(current, "title")
        parent_aid = _attr(current, "automation_id")
        stable_parent_aid = parent_aid if parent_aid and not _TRANSIENT_ID_RE.match(parent_aid) else None
        if parent_title or stable_parent_aid:
            fields: dict[str, str] = {"parent_control_type": current.tag}
            if stable_parent_aid:
                fields["parent_automation_id"] = stable_parent_aid
            if parent_title:
                match = _VOLATILE_TITLE_SPLIT_RE.search(parent_title)
                if match is not None and parent_title[: match.start()].strip():
                    fields["parent_title_re"] = f"^{re.escape(parent_title[: match.start()].strip())}"
                else:
                    fields["parent_title"] = parent_title
            if len(_matching_parents(root, fields)) == 1:
                return fields
        current = parent_map.get(current)
    return {}


def _format_candidate_description(elem: ET.Element, parent_map: dict[ET.Element, ET.Element]) -> str:
    parts: list[str] = [elem.tag]
    title = _attr(elem, "title")
    automation_id = _attr(elem, "automation_id")
    if title:
        parts.append(f"title='{_clip(title, 60)}'")
    if automation_id:
        parts.append(f"aid='{_clip(automation_id, 40)}'")
    ancestor = parent_map.get(elem)
    while ancestor is not None:
        ancestor_title = _attr(ancestor, "title")
        if ancestor_title:
            parts.append(f"in {ancestor.tag} '{_clip(ancestor_title, 40)}'")
            break
        ancestor = parent_map.get(ancestor)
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
