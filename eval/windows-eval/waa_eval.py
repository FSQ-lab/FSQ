# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read-only original case identities and exhaustive native-rule coverage inventory."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from native_rules import case_coverage

DEFAULT_CASES_ROOT = Path(__file__).resolve().parent / "waa_cases"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def resolve_case_paths(source: Path | None = None) -> tuple[Path, Path | None]:
    """Resolve (examples_dir, assets_dir) from eval/windows-eval/waa_cases or an explicit cases directory."""
    root = (source or DEFAULT_CASES_ROOT).resolve()
    bundled_examples = root / "evaluation_examples_windows"
    if bundled_examples.is_dir():
        bundled_assets = root / "assets"
        return bundled_examples, bundled_assets if bundled_assets.is_dir() else None
    if (root / "test_all.json").is_file():
        sibling_assets = root.parent / "assets"
        return root, sibling_assets if sibling_assets.is_dir() else None
    bundled_assets = root / "assets"
    return bundled_examples, bundled_assets if bundled_assets.is_dir() else None


@dataclass(frozen=True)
class OriginalCase:
    domain: str
    task_id: str
    path: Path

    def load(self) -> dict[str, Any]:
        case = json.loads(self.path.read_bytes())
        if not isinstance(case["id"], str) or not isinstance(case["instruction"], str):
            raise ValueError(f"Invalid original case identity: {self.path}")
        if not isinstance(case.get("config", []), list) or not isinstance(case["evaluator"], dict):
            raise ValueError(f"Invalid original configuration: {self.path}")
        return case

    def identity(self) -> dict[str, str]:
        return {"domain": self.domain, "id": self.task_id, "config_id": self.load()["id"], "sha256": sha256(self.path), "path": str(self.path)}


class CaseSuite:
    def __init__(self, cases_dir: Path | None = None, variant: str = "examples"):
        self.cases_dir = (cases_dir or DEFAULT_CASES_ROOT).resolve(strict=True)
        self.examples, self.assets_dir = resolve_case_paths(self.cases_dir)
        if variant not in {"examples", "examples_noctxt"}:
            raise ValueError("Only original examples or examples_noctxt are allowed")
        self.variant = variant
        manifest = json.loads((self.examples / "test_all.json").read_bytes())
        self.cases: list[OriginalCase] = []
        for domain, ids in manifest.items():
            if not isinstance(ids, list):
                raise ValueError("Invalid original manifest")
            for task_id in ids:
                for token in (domain, task_id):
                    if not isinstance(token, str) or Path(token).name != token or token in {".", ".."}:
                        raise ValueError("Unsafe original case path")
                case = OriginalCase(domain, task_id, self.examples / variant / domain / f"{task_id}.json")
                case.load()  # Validate the ENTIRE manifest, not just a selected subset.
                self.cases.append(case)
        if len({(c.domain, c.task_id) for c in self.cases}) != len(self.cases):
            raise ValueError("Duplicate original manifest entries")

    def select(self, *, smoke: bool = False, domains: list[str] | None = None, ids: list[str] | None = None) -> list[OriginalCase]:
        if smoke and (domains or ids):
            raise ValueError("Smoke cannot be combined with domain/id filters")
        if domains and not set(domains) <= {c.domain for c in self.cases}:
            raise ValueError("Unknown original domain")
        if ids and not set(ids) <= {c.task_id for c in self.cases}:
            raise ValueError("Unknown original case ID")
        selected = [c for c in self.cases if (not smoke or c.domain == "notepad") and (not domains or c.domain in domains) and (not ids or c.task_id in ids)]
        if not selected:
            raise ValueError("Empty selection")
        return selected

    def inventory(self) -> dict[str, Any]:
        files = [self.examples / "test_all.json"]
        upstream_meta = self.cases_dir / "UPSTREAM_SOURCE.json"
        if upstream_meta.is_file():
            meta = json.loads(upstream_meta.read_bytes())
            source_revision = str(meta.get("waa_revision", "bundled"))
            files.append(upstream_meta)
        else:
            source_revision = "bundled"
        history_seed = (self.assets_dir / "history_empty.sqlite") if self.assets_dir else None
        if history_seed is not None and history_seed.is_file():
            files.append(history_seed)
        cases = []
        rules = {stage: Counter() for stage in ("setup", "result", "expected", "metric")}
        gaps = {stage: Counter() for stage in rules}
        for case in self.cases:
            config = case.load()
            coverage = case_coverage(config)
            for stage, required in coverage["rules"].items():
                rules[stage].update(required)
            for gap in coverage["gaps"]:
                gaps[gap["stage"]].update([gap["rule"] + ":" + gap["reason"]])
            cases.append({**case.identity(), "coverage": coverage, "required_apps": config.get("related_apps", []), "environment_readiness": "not_verified"})
        complete = sum(c["coverage"]["fully_supported"] for c in cases)
        categories = Counter(gap["category"] for case in cases for gap in case["coverage"]["gaps"])
        blocked_by_category = {category: sum(any(gap["category"] == category for gap in case["coverage"]["gaps"]) for case in cases) for category in ("implementation", "environment", "protocol")}
        return {
            "scoring_implementation": "native-repair/v2",
            "source_revision": source_revision,
            "variant": self.variant,
            "case_count": len(self.cases),
            "cases": cases,
            "reference_sources": {str(p.relative_to(self.cases_dir)) if p.is_relative_to(self.cases_dir) else p.name: sha256(p) for p in files},
            "coverage_summary": {"fully_supported": complete, "blocked": len(cases) - complete, "definition": "static rules only; guest apps/assets/CLI readiness not verified"},
            "required_rules": {stage: dict(counts) for stage, counts in rules.items()},
            "rule_gaps": {stage: dict(counts) for stage, counts in gaps.items()},
            "gap_occurrences_by_category": dict(categories),
            "blocked_cases_by_category": blocked_by_category,
            "environment_unverified_cases": len(cases),
            "optional_dependencies": sorted({name for case in cases for name in case["coverage"]["optional_libraries"]}),
        }
