# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import copy
import hashlib
import json

import pytest
from organize_output import organize
from output_layout import auxiliary_directory, create_run_directory, read_json, save_report, update_index, write_json


def recorded_run(directory, *, status="scored", score=1):
    case = directory / "notepad" / "case-1"
    (case / "artifacts").mkdir(parents=True)
    (case / "artifacts" / "actual.txt").write_bytes(b"22")
    return {
        "mode": "execution",
        "state": "completed",
        "fsq_revision": "fixture",
        "fsq_sources": {f"source-{i}.py": "f" * 64 for i in range(100)},
        "eval_sources": {"run.py": "f" * 64},
        "original_suite": {"case_count": 154, "cases": [{"id": str(i)} for i in range(154)]},
        "selected": [{"domain": "notepad", "id": "case-1"}],
        "results": [
            {
                "domain": "notepad",
                "id": "case-1",
                "status": status,
                "score": score,
                "fsq_exit_code": 0,
                "coverage": {"full_detail": True},
                "evidence_files": [{"role": "result", "status": "preserved", "path": "artifacts\\actual.txt", "sha256": hashlib.sha256(b"22").hexdigest()}],
            }
        ],
    }


def test_prechecks_and_real_runs_are_separate(tmp_path):
    run = create_run_directory(tmp_path, "execution", "notepad")
    inventory = create_run_directory(tmp_path, "inventory", "all")
    assert run.parent == tmp_path / "runs"
    assert inventory.parent == tmp_path / "archive" / "inventory"
    assert "notepad" in run.name


def test_compact_report_preserves_provenance_and_case_details(tmp_path):
    directory = tmp_path / "run"
    original = recorded_run(directory)
    before = copy.deepcopy(original)
    compact = save_report(directory, original)
    assert original == before
    assert "original_suite" not in compact and "fsq_sources" not in compact
    assert read_json(directory / "manifest.json")["original_suite"] == original["original_suite"]
    assert read_json(directory / compact["results"][0]["details_file"]) == original["results"][0]
    assert len(json.dumps(compact)) < len(json.dumps(original)) / 2
    save_report(directory, compact)
    assert read_json(directory / compact["results"][0]["details_file"]) == original["results"][0]


def test_index_links_and_subset_score_are_explicit(tmp_path):
    directory = tmp_path / "runs" / "20260101-notepad"
    save_report(directory, recorded_run(directory))
    summary = update_index(tmp_path)
    assert summary["scored_cases"] == 1 and summary["full_suite_mean"] is None
    assert summary["mean_scored_cases"] == 1
    assert (tmp_path / summary["cases"][0]["source_report"]).exists()
    assert (tmp_path / summary["cases"][0]["text_evidence"][0]["path"]).read_bytes() == b"22"
    assert "不是全量通过率" in (tmp_path / "index.html").read_text(encoding="utf-8")


def test_html_does_not_execute_status_text(tmp_path):
    directory = tmp_path / "runs" / "20260101-notepad"
    save_report(directory, recorded_run(directory, status="<script>bad</script>", score=None))
    update_index(tmp_path)
    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "<script>bad</script>" not in html and "&lt;script&gt;" in html


def test_index_uses_actual_case_goal_policy_instead_of_legacy_run_policy(tmp_path):
    from goal_context import CHROME_GOAL_POLICY, GOAL_POLICY

    directory = tmp_path / "runs" / "20261202-chrome"
    report = recorded_run(directory)
    (directory / "notepad").rename(directory / "chrome")
    report["execution_goal_policy"] = GOAL_POLICY
    report["selected"][0]["domain"] = "chrome"
    result = report["results"][0]
    result["domain"] = "chrome"
    result["goal_context"] = {
        "policy": CHROME_GOAL_POLICY,
        "target_application": "Google Chrome",
        "original_instruction": "Original",
        "submitted_goal": "Prepared profile context. Original",
        "case_adaptation": {"manifest_sha256": "a" * 64},
    }
    save_report(directory, report)
    summary = update_index(tmp_path)
    assert summary["cases"][0]["execution_goal_policy"] == CHROME_GOAL_POLICY
    app = next(app for app in summary["applications"] if app["domain"] == "chrome")
    assert app["case_adaptation_manifests"] == ["a" * 64]
    assert "profile" in app["goal_policy_display"]


def test_auxiliary_paths_accept_new_and_legacy_but_not_external(tmp_path):
    runtime = tmp_path / ".runtime" / "snapshot"
    legacy = tmp_path / "output" / "snapshot"
    for path in (runtime, legacy):
        path.mkdir(parents=True)
        assert auxiliary_directory(tmp_path, path, ".runtime") == path
    with pytest.raises(ValueError):
        auxiliary_directory(tmp_path, tmp_path.parent, ".runtime")


def test_migration_keeps_text_and_runtime_bytes(tmp_path):
    output = tmp_path / "output"
    legacy = output / "00000000-0000-0000-0000-000000000001"
    report = recorded_run(legacy)
    write_json(legacy / "report.json", report)
    runtime = output / "waa-site"
    runtime.mkdir()
    (runtime / "fixture.txt").write_bytes(b"runtime")
    result = organize(tmp_path, apply=True)
    assert result["scored_cases"] == 1
    assert (tmp_path / ".runtime" / "waa-site" / "fixture.txt").read_bytes() == b"runtime"
    summary = read_json(output / "summary.json")
    assert (output / summary["cases"][0]["text_evidence"][0]["path"]).read_bytes() == b"22"
    assert not legacy.exists()
    assert read_json(output / "archive" / "layout-migration.json")["deleted_files"] == 0
    history = read_json(output / "archive" / "layout-migration.json")
    organize(tmp_path, apply=True)
    assert read_json(output / "archive" / "layout-migration.json") == history


def test_migration_collision_is_detected_before_any_move(tmp_path):
    output = tmp_path / "output"
    (output / "waa-site").mkdir(parents=True)
    (tmp_path / ".runtime" / "waa-site").mkdir(parents=True)
    with pytest.raises(ValueError):
        organize(tmp_path, apply=True)
    assert (output / "waa-site").is_dir()
