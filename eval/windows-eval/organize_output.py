# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""One-time non-destructive migration of legacy evaluation output."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime

from output_layout import read_json, save_report, update_index, write_json
from wsb_driver import EVAL_ROOT, wsb_run

AUXILIARY = {
    "pip-cache": ".cache",
    "uv-cache": ".cache",
    "ruff-cache": ".cache",
    "case-assets": ".cache",
    "shared-apps": ".cache",
    "waa-site": ".runtime",
    "vc-dlls": ".runtime",
    "provider-snapshot": ".runtime",
    "install-tmp": ".tmp",
    "test-tmp": ".tmp",
}


def migration_plan(root):
    output = root / "output"
    plan = []
    for source in sorted(output.iterdir()):
        name = source.name
        if name in {"runs", "apps", "archive", "index.html", "summary.json", "latest.json"}:
            continue
        if name in AUXILIARY:
            destination = root / AUXILIARY[name] / name
            kind = "auxiliary"
        elif name == "notepad-summary-20261130.json":
            destination = output / "archive" / "summaries" / name
            kind = "summary"
        elif source.is_dir() and (re.fullmatch(r"[0-9a-f-]{36}", name) or name.startswith("notepad-provision-")):
            report_path = source / "report.json"
            manifest_path = source / "manifest.json"
            report = read_json(report_path) if report_path.is_file() else read_json(manifest_path) if manifest_path.is_file() else {}
            scored = [row for row in report.get("results", []) if row.get("status") == "scored"]
            if report.get("mode") == "execution" and scored:
                suffix = "notepad-count" if scored[0]["id"].startswith("a7d4b6c5") else "notepad-partial" if report.get("stopped") else scored[0]["domain"]
                stamp = source.stat().st_ctime
                label = datetime.fromtimestamp(stamp).strftime("%Y%m%d-%H%M%S")
                destination = output / "runs" / f"{label}-{suffix}-{name[:8]}"
                kind = "result"
            else:
                kind = "provisioning" if name.startswith("notepad-provision-") else report.get("mode", "unknown")
                if kind == "execution":
                    kind = "failed-runs"
                if kind not in {"inventory", "diagnostics", "provisioning", "failed-runs"}:
                    kind = "unknown"
                destination = output / "archive" / kind / name
        else:
            kind = "other"
            destination = output / "archive" / "other" / name
        if source.is_symlink() or source.is_junction() or not source.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Refusing an external/symlink source: {name}")
        if destination.exists() or not destination.parent.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"Unsafe or existing migration destination: {destination}")
        plan.append((source, destination, kind))
    return plan


def organize(root, *, apply=False):
    plan = migration_plan(root)
    counts = {}
    for _, _, kind in plan:
        counts[kind] = counts.get(kind, 0) + 1
    if not apply:
        return {"mode": "preview", "moves": len(plan), "categories": counts}
    moved = []
    try:
        for source, destination, kind in plan:
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.rename(destination)
            moved.append((source, destination, kind))
    except OSError:
        for source, destination, _ in reversed(moved):
            destination.rename(source)
        raise
    mapping = {source.relative_to(root).as_posix(): destination.relative_to(root).as_posix() for source, destination, _ in moved}
    archive = root / "output" / "archive"
    archive.mkdir(exist_ok=True)
    history_path = archive / "layout-migration.json"
    if moved:
        history = read_json(history_path) if history_path.is_file() else {"moves": {}, "categories": {}, "deleted_files": 0}
        history["moves"].update(mapping)
        for kind, count in counts.items():
            history["categories"][kind] = history["categories"].get(kind, 0) + count
        write_json(history_path, history)
    for _, destination, kind in moved:
        if kind == "result":
            report = read_json(destination / "report.json")
            report["state"] = "partial" if report.get("stopped") else "completed"
            save_report(destination, report)
        elif kind == "summary":
            summary = read_json(destination)
            for row in summary.get("cases", []):
                old = "output/" + row["source_report"].replace("\\", "/")
                for old_root, new_root in mapping.items():
                    if old.startswith(old_root + "/"):
                        new = root.joinpath(*new_root.split("/"), *old[len(old_root) :].lstrip("/").split("/"))
                        row["source_report"] = "../../" + new.relative_to(root / "output").as_posix()
                        break
            write_json(destination, summary)
    summary = update_index(root / "output")
    return {"mode": "organized", "moves": len(plan), "categories": counts, "scored_cases": summary["scored_cases"], "index": str(root / "output" / "index.html")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Move known legacy files; without this flag only show the plan")
    args = parser.parse_args()
    if args.apply:
        environments = read_json_text(wsb_run(["list", "--raw"], timeout=15).stdout)
        if environments.get("WindowsSandboxEnvironments") != []:
            raise RuntimeError("Stop the active Sandbox before reorganizing its files")
    print(json.dumps(organize(EVAL_ROOT, apply=args.apply), ensure_ascii=False))


def read_json_text(text):
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("Unknown Windows Sandbox listing")
    return value


if __name__ == "__main__":
    main()
