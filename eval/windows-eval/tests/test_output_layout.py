# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import copy
import hashlib
import json

import pytest
from goal_context import CHROME_GOAL_POLICY, CHROME_OVERRIDES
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


def test_compact_report_keeps_final_execution_progress(tmp_path):
    directory = tmp_path / "run"
    report = recorded_run(directory)
    progress = {"phase": "finished", "phase_status": "blocked", "outcome": "blocked_rule", "score": None}
    report["results"][0]["execution_progress"] = progress
    compact = save_report(directory, report)
    assert compact["results"][0]["execution_progress"] == progress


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


def chrome_debug_ledger(output):
    overrides = read_json(CHROME_OVERRIDES)
    scores = [1] * 8 + [0.8991184893502774] + [0] * 5 + [None] * 3
    entries = []
    for (task_id, definition), score in zip(overrides["cases"].items(), scores, strict=True):
        path = output / "archive" / "debug" / "latest" / "chrome" / task_id / "result.json"
        path.parent.mkdir(parents=True)
        row = {
            "domain": "chrome",
            "id": task_id,
            "status": "scored" if score is not None else "blocked_guest",
            "score": score,
            "fsq_exit_code": 0 if score == 1 else 1,
            "case_sha256": definition["source_sha256"],
            "session_mode": "per_app_debug_preserve/v1",
            "applications": [{"application": "chrome", "version": "test-version"}],
            "goal_context": {"policy": CHROME_GOAL_POLICY, "case_adaptation": {"manifest_sha256": "a" * 64}},
        }
        write_json(path, row)
        entries.append({key: row[key] for key in ("id", "status", "score", "fsq_exit_code")} | {"report": path.relative_to(output).as_posix()})
    ledger = {
        "kind": "latest_independent_debug_reruns",
        "total_cases": 17,
        "updated_at": "fixture",
        "not_a_formal_benchmark_mean": True,
        "cases": entries,
        "limitations": ["Prepared-window handoff is not fixed.", "<script>unsafe note</script>"],
    }
    write_json(output / "chrome-single-reruns.json", ledger)
    (output / "chrome-single-reruns.html").write_text("<html>Chrome latest attempts</html>", encoding="utf-8")
    return ledger


def test_index_includes_chrome_debug_without_mixing_formal_scores(tmp_path):
    directory = tmp_path / "runs" / "formal-notepad"
    save_report(directory, recorded_run(directory))
    chrome_debug_ledger(tmp_path)
    stale = tmp_path / "archive" / "debug" / "cancelled-batch" / "report.json"
    stale.parent.mkdir(parents=True)
    write_json(stale, {"results": [{"domain": "chrome", "id": "stale", "score": 1}]})
    summary = update_index(tmp_path)
    assert summary["recorded_cases"] == summary["scored_cases"] == 1
    assert summary["mean_scored_cases"] == 1 and summary["full_suite_mean"] is None
    chrome = summary["debug_applications"][0]
    assert chrome["processed_cases"] == 17 and chrome["scored_cases"] == 14 and chrome["unscored_cases"] == 3
    assert chrome["full_score_cases"] == 8 and chrome["partial_score_cases"] == 1 and chrome["zero_score_cases"] == 5
    assert chrome["score_sum"] == pytest.approx(8.899118489350277)
    assert chrome["full_app_mean"] is None and chrome["mean_scored_cases"] is None
    assert len(chrome["cases"]) == 17 and chrome["all_cases_processed"]
    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "chrome-single-reruns.html" in html and "17/17" in html and "8.8991" in html
    assert "Prepared-window handoff is not fixed." in html
    assert "<script>unsafe note</script>" not in html and "&lt;script&gt;unsafe note&lt;/script&gt;" in html
    assert read_json(tmp_path / "summary.json")["debug_applications"] == summary["debug_applications"]


@pytest.mark.parametrize("problem", ["duplicate", "path_escape", "score_mismatch", "source_mismatch"])
def test_index_rejects_invalid_chrome_debug_records(tmp_path, problem):
    ledger = chrome_debug_ledger(tmp_path)
    row = ledger["cases"][0]
    if problem == "duplicate":
        ledger["cases"].append(dict(row))
    elif problem == "path_escape":
        row["report"] = "../outside.json"
    elif problem == "score_mismatch":
        row["score"] = 0
    else:
        path = tmp_path / row["report"]
        details = read_json(path)
        details["case_sha256"] = "0" * 64
        write_json(path, details)
    write_json(tmp_path / "chrome-single-reruns.json", ledger)
    with pytest.raises(ValueError, match="Chrome debug"):
        update_index(tmp_path)


def test_index_without_chrome_debug_ledger_keeps_empty_debug_section(tmp_path):
    assert update_index(tmp_path)["debug_applications"] == []
