# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
from types import SimpleNamespace
from unittest import mock

import pytest

from diagnostics import SandboxFailure, error_evidence
from wsb_driver import SandboxSession, wsb_run


def test_wsb_failure_actionable_without_echoing_secret(monkeypatch):
    monkeypatch.setattr("wsb_driver.subprocess.run", lambda *a, **k: SimpleNamespace(returncode=5, stdout='{"ErrorCode":5,"Message":"secret-token"}', stderr="credential"))
    with pytest.raises(SandboxFailure) as caught:
        wsb_run(["start", "--id", "owned", "--raw"])
    evidence = error_evidence(caught.value)
    assert evidence["stage"] == "wsb.start" and evidence["details"]["exit_code"] == 5
    assert "secret" not in json.dumps(evidence) and "credential" not in json.dumps(evidence)
    assert evidence["action"]


def test_start_never_opens_or_enumerates_host_desktop(monkeypatch):
    import ctypes

    if hasattr(ctypes, "WinDLL"):
        monkeypatch.setattr(ctypes, "WinDLL", mock.Mock(side_effect=AssertionError("Host desktop API forbidden")))
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps({"Id": args[2]}) if args[0] == "start" else '{"WindowsSandboxEnvironments": []}')

    with SandboxSession(run=run):
        pass
    assert [args[0] for args in calls] == ["list", "start", "stop"]


def test_failed_start_confirmed_absent(monkeypatch):
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "start":
            raise SandboxFailure("wsb.start", "start_failed", "Check Windows Sandbox service.")
        return SimpleNamespace(stdout='{"WindowsSandboxEnvironments": []}')

    with pytest.raises(SandboxFailure) as caught, SandboxSession(run=run):
        pass
    assert caught.value.cleanup == "no_session_created"
    assert all(args[0] != "stop" for args in calls)


@pytest.mark.parametrize("partial", [False, True])
def test_report_records_action_and_no_created_session(tmp_path, monkeypatch, capsys, partial):
    import run as driver

    root = tmp_path
    output = root / "output"
    snapshot = output / "config-snapshot"
    snapshot.mkdir(parents=True)
    (snapshot / "config.yaml").write_text("PRIVATE_TOKEN_MUST_NOT_LEAK")
    base = root / "base"
    base.mkdir()
    python = base / "python.exe"
    python.write_bytes(b"not executed")
    site = root / "site"
    site.mkdir()
    args = SimpleNamespace(
        cases_dir=driver.DEFAULT_CASES_ROOT,
        variant="examples",
        smoke=True,
        domain=None,
        case_id=None,
        output=output,
        execute=True,
        diagnose_applications=False,
        confirm_isolated_desktop=True,
        runtime_python=python,
        python_base=base,
        site_packages=[site],
        optional_site_packages=[],
        fsq_config_snapshot=snapshot,
        baseline_label="mock",
        fsq_timeout=300,
        session_timeout=600,
        guest_bootstrap=None,
        notepad_artifact=None,
        chrome_artifact=None,
        asset_cache=None,
        dll_dir=None,
        allow_case_downloads=False,
    )
    monkeypatch.setattr(driver, "EVAL_ROOT", root)
    monkeypatch.setattr(driver, "arguments", lambda: args)
    failure = SandboxFailure("wsb.start", "start_failed", "Check Sandbox startup permissions.", winerror=5)

    def fail_application(args, cases, sources, directory):
        if partial:
            case_dir = directory / cases[0].task_id
            case_dir.mkdir(parents=True)
            (case_dir / "request.json").write_text(json.dumps({"sandbox_id": "owned"}))
            (case_dir / "result.json").write_text(json.dumps({"status": "scored", "score": 1, "case_sha256": "wrong", "sandbox_id": "owned"}))
        raise failure

    monkeypatch.setattr(driver, "execute_application", fail_application)
    assert driver.main() == 2
    reports = list(output.glob("archive/debug/*/report.json"))
    report = json.loads(reports[0].read_bytes())
    assert report["stopped"]["cleanup"] == "no_session_created"
    assert report["stopped"]["code"] == "start_failed"
    assert report["stopped"]["details"]["winerror"] == 5
    if partial:
        assert report["results"][0]["status"] == "blocked_guest"
        assert report["results"][0]["score"] is None
        assert next(output.rglob("untrusted-result.json")).is_file()
    assert "PRIVATE_TOKEN_MUST_NOT_LEAK" not in json.dumps(report) + capsys.readouterr().out
