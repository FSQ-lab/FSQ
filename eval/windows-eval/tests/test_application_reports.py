# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import io
import json
import sys

from application_reports import application_summary, emit_application_result
from output_layout import read_json, save_report, update_index


def case(task_id, *, status="scored", score=1, attempted=True):
    return {"domain": "notepad", "id": task_id, "status": status, "score": score, "attempted": attempted, "source_report": "runs/fixture/report.json"}


def test_subset_is_not_an_entire_completed_app():
    app = application_summary("notepad", {"first", "second"}, [case("first")])
    assert not app["complete"] and app["state"] == "partial"
    assert app["processed_cases"] == 1 and app["total_cases"] == 2
    assert app["full_app_mean"] is None


def test_completed_app_distinguishes_real_zero_from_unscored():
    app = application_summary("notepad", {"first", "second"}, [case("first"), case("second", score=0)])
    assert app["complete"] and app["full_app_mean"] == 0.5
    assert app["full_score_cases"] == 1 and app["not_full_score_cases"] == 1
    app = application_summary("notepad", {"first", "second"}, [case("first"), case("second", status="scoring_error", score=None)])
    assert app["all_cases_processed"] and not app["complete"]
    assert app["state"] == "completed_with_unscored"
    assert app["mean_scored_cases"] == 1 and app["full_app_mean"] is None


def test_selected_but_unattempted_cases_do_not_finish_app():
    app = application_summary("notepad", {"first", "second"}, [case("first"), case("second", status="blocked", score=None, attempted=False)])
    assert app["processed_cases"] == 1 and not app["complete"]


def test_changed_definition_does_not_reuse_old_score():
    row = dict(case("first"), case_sha256="a" * 64)
    app = application_summary("notepad", {"first": "b" * 64}, [row])
    assert not app["complete"] and app["definition_mismatches"] == 1
    assert app["scored_cases"] == 0


def test_app_report_link_and_console_brief(tmp_path, capsys):
    directory = tmp_path / "runs" / "20260101-notepad"
    directory.mkdir(parents=True)
    report = {
        "mode": "execution",
        "state": "completed",
        "original_suite": {"case_count": 1, "cases": [{"domain": "notepad", "id": "case-1"}]},
        "selected": [{"domain": "notepad", "id": "case-1"}],
        "results": [case("case-1")],
    }
    save_report(directory, report)
    summary = update_index(tmp_path)
    app = next(row for row in summary["applications"] if row["domain"] == "notepad")
    assert app["complete"]
    assert (tmp_path / app["report"]).exists()
    saved = read_json(tmp_path / "apps" / "notepad" / "report.json")
    assert saved["full_score_cases"] == 1
    emit_application_result(tmp_path, summary["applications"], "notepad", 1)
    output = capsys.readouterr().err
    assert "Notepad：已完成" in output and "评测结果：file:" in output


def test_runner_emits_one_brief_after_entire_selected_app(tmp_path, monkeypatch, capsys):
    import run as driver

    monkeypatch.setattr(driver, "EVAL_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run.py", "--execute", "--smoke", "--reset-between-cases", "--output", str(tmp_path / "output")])
    monkeypatch.setattr(driver, "validate_execution", lambda *_: None)
    monkeypatch.setattr(driver, "execute_application", lambda args, cases, *_: [{"status": "scored", "score": 1, "fsq_exit_code": 0} for _ in cases])
    assert driver.main() == 0
    captured = capsys.readouterr()
    assert captured.err.count("Notepad：已完成") == 1
    assert captured.err.count("评测结果：") == 1
    assert json.loads(captured.out)["summary"]["scored_cases"] == 2


def test_app_brief_is_readable_with_legacy_windows_encoding(tmp_path, monkeypatch):
    data = io.BytesIO()
    stream = io.TextIOWrapper(data, encoding="cp1252", write_through=True)
    monkeypatch.setattr(sys, "stderr", stream)
    app = application_summary("notepad", {"first"}, [case("first")])
    app["report"] = "apps/notepad/index.html"
    emit_application_result(tmp_path, [app], "notepad", 1)
    assert "Notepad：已完成" in data.getvalue().decode("utf-8")


def test_app_report_uses_actual_target_version_not_another_installed_app():
    row = dict(case("first"), applications=[{"application": "chrome", "version": "1.2.3.4"}, {"application": "msedge", "version": "9.9.9.9"}])
    app = application_summary("notepad", {"first"}, [row])
    assert app["app_version"] is None
    row["domain"] = "chrome"
    app = application_summary("chrome", {"first"}, [row])
    assert app["app_version"] == "1.2.3.4" and app["version_recorded_cases"] == 1


def test_mixed_app_versions_are_not_a_single_version_result():
    first = dict(case("first"), applications=[{"application": "notepad", "version": "1.2.3.4"}])
    second = dict(case("second"), applications=[{"application": "notepad", "version": "2.3.4.5"}])
    app = application_summary("notepad", {"first", "second"}, [first, second])
    assert app["version_state"] == "mixed" and app["app_version"] is None
    assert app["full_app_mean"] is None
