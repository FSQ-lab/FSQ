# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
from unittest import mock

import pytest

from case_progress import CaseProgress


def spec():
    return {"case_id": "fixture", "domain": "notepad", "case_sha256": "a" * 64, "sandbox_id": "owned"}


def test_case_progress_persists_ordered_stage_history(tmp_path):
    progress = CaseProgress(tmp_path, spec())
    for phase in ("preparing", "setup", "fsq", "evidence_export", "eval", "cleanup"):
        progress.record(phase, "running")
        progress.record(phase, "completed")
    progress.record("finished", "completed", outcome="scored", score=0, fsq_exit_code=1)
    saved = json.loads((tmp_path / "case-status.json").read_bytes())
    assert saved == progress.snapshot()
    assert saved["case_id"] == "fixture" and saved["phase"] == "finished"
    assert saved["score"] == 0 and saved["fsq_exit_code"] == 1
    assert [entry["sequence"] for entry in saved["history"]] == list(range(1, 14))
    assert all(entry["at"] for entry in saved["history"])
    assert saved["phase_started_at"] and saved["updated_at"]
    snapshot = progress.snapshot()
    snapshot["history"].clear()
    assert progress.snapshot()["history"]


def test_progress_distinguishes_blocked_eval_from_fsq_success(tmp_path):
    progress = CaseProgress(tmp_path, spec())
    progress.record("fsq", "completed", fsq_exit_code=0)
    progress.record("eval", "running")
    progress.record("eval", "blocked", eval_status="blocked_rule", score=None, failure_stage="postconfig")
    assert progress.snapshot()["phase_status"] == "blocked"
    assert progress.snapshot()["fsq_exit_code"] == 0
    assert progress.snapshot()["score"] is None


def test_progress_rejects_unknown_fields_without_leaking_values(tmp_path):
    progress = CaseProgress(tmp_path, spec() | {"goal": "private-goal", "auth": "private-auth"})
    with pytest.raises(ValueError):
        progress.record("fsq", "running", goal="private-goal")
    progress.record("fsq", "running")
    text = (tmp_path / "case-status.json").read_text(encoding="utf-8")
    assert "private-goal" not in text and "private-auth" not in text
    with pytest.raises(ValueError):
        progress.record("unknown", "running")


def test_progress_publication_failure_is_explicit_not_a_case_failure(tmp_path, monkeypatch, caplog):
    import case_progress

    monkeypatch.setattr(case_progress, "write_json", mock.Mock(side_effect=PermissionError("fixture")))
    progress = CaseProgress(tmp_path, spec())
    progress.record("cleanup", "completed")
    assert progress.snapshot()["publication_errors"][0]["exception"] == "PermissionError"
    assert "Case progress" in caplog.text


def test_retained_progress_failure_cannot_skip_app_cleanup(tmp_path, monkeypatch):
    import guest_runner

    home = tmp_path / "home"
    exchange = tmp_path / "exchange"
    home.mkdir()
    exchange.mkdir()
    close = mock.Mock(return_value=[])
    monkeypatch.setattr("case_progress.write_json", mock.Mock(side_effect=PermissionError("fixture")))
    monkeypatch.setattr(guest_runner, "HOME", home)
    monkeypatch.setattr(guest_runner, "EXCHANGE", exchange)
    monkeypatch.setattr(guest_runner, "SCRATCH", home)
    monkeypatch.setattr(guest_runner, "configure_runtime", lambda _: None)
    monkeypatch.setattr(guest_runner, "validate_case_entry", lambda *args, **kwargs: {})
    monkeypatch.setattr(guest_runner, "require_guest", lambda: None)
    result = guest_runner.run_retained_case(
        spec() | {"domain": "notepad", "fsq_sources": {}},
        exchange,
        processes_factory=lambda _: type("Processes", (), {"close": staticmethod(close)})(),
        application_probe=lambda _: {},
        case_runner=lambda _, **kwargs: {"status": "scored", "score": 1, "fsq_exit_code": 0},
    )
    close.assert_called_once_with()
    assert result["status"] == "scored" and result["score"] == 1
    assert result["application_cleanup"] == "closed_verified_app_and_helpers"
    assert result["execution_progress"]["publication_errors"]
