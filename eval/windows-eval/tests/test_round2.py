# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from cli_evidence import project
from diagnostics import SandboxFailure
from wsb_driver import SandboxSession


def test_terminal_projection_keeps_code_not_secret_strings():
    data = {
        "schema_version": "fsq.machine/v1",
        "type": "error",
        "operation": "quick-test.run",
        "status": "error",
        "error": {
            "code": "quick_test.insufficient",
            "category": "request_validation",
            "message": "SECRET",
            "action": "SECRET",
            "details": {"stage": "sufficiency", "http_status": 400, "token": "SECRET", "source": "SECRET"},
        },
    }
    projected = project(json.dumps(data))
    assert projected["error"]["code"] == "quick_test.insufficient"
    assert projected["error"]["stage"] == "sufficiency"
    assert projected["error"]["details"]["http_status"] == 400
    assert "SECRET" not in json.dumps(projected)


def test_jsonl_last_terminal_and_malformed_no_guess():
    terminal = {"schema_version": "fsq.machine/v1", "type": "result", "operation": "quick-test.run", "status": "success", "result": {"status": "completed", "goal": "SECRET"}}
    output = project("arbitrary SECRET\n" + json.dumps(terminal))
    assert output["result_status"] == "completed" and "SECRET" not in json.dumps(output)
    assert project("not json")["parse_status"] == "no_terminal"


def test_connect_rejects_unrelated_sandbox_before_client_launch(monkeypatch):
    execute = mock.Mock(return_value=SimpleNamespace(stdout='{"WindowsSandboxEnvironments": [{"Id": "unrelated"}]}'))
    session = SandboxSession(run=execute)
    launch = mock.Mock()
    monkeypatch.setattr("wsb_driver.subprocess.Popen", launch)
    with pytest.raises(SandboxFailure) as caught:
        session.connect()
    assert caught.value.evidence["code"] == "exclusive_session_unconfirmed"
    launch.assert_not_called()


def test_application_error_stage_derived_without_message():
    data = {
        "schema_version": "fsq.machine/v1",
        "operation": "quick-test.run",
        "type": "error",
        "status": "error",
        "error": {"code": "quick_test.application_not_found", "category": "request_validation", "message": "SECRET"},
    }
    output = project(json.dumps(data))
    assert output["error"]["stage"] == "application_discovery"
    assert output["error"]["stage_source"] == "derived_from_stable_code"
    assert "SECRET" not in json.dumps(output)


def test_connect_probes_owned_guest_without_focus_handoff(monkeypatch, capsys):
    progress = mock.Mock()
    session = SandboxSession(progress=progress)
    execute = mock.Mock(return_value=SimpleNamespace(stdout=json.dumps({"WindowsSandboxEnvironments": [{"Id": session.sandbox_id}]})))
    session.run = execute
    monkeypatch.setattr("wsb_driver.subprocess.Popen", mock.Mock(return_value=SimpleNamespace(poll=lambda: None)))
    monkeypatch.setattr("wsb_driver.time.sleep", lambda _: None)
    session.connect()
    assert execute.call_count == 2
    assert execute.call_args.args[0][:3] == ["exec", "--id", session.sandbox_id]
    assert "host.focus.awaiting_user" not in [call.args[0] for call in progress.call_args_list]
    assert not capsys.readouterr().err
    progress.assert_any_call("guest.login_ready")


def test_guest_login_timeout_retains_actual_guest_failure(monkeypatch):
    session = SandboxSession()

    def run(args, **kwargs):
        if args[0] == "list":
            return SimpleNamespace(stdout=json.dumps({"WindowsSandboxEnvironments": [{"Id": session.sandbox_id}]}))
        raise SandboxFailure("wsb.exec", "guest_login_unavailable", "Guest has not logged in.")

    session.run = run
    monkeypatch.setattr("wsb_driver.subprocess.Popen", lambda *args, **kwargs: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr("wsb_driver.time.monotonic", mock.Mock(side_effect=[0, 1, 100]))
    monkeypatch.setattr("wsb_driver.time.sleep", lambda _: None)
    with pytest.raises(SandboxFailure) as caught:
        session.connect()
    assert caught.value.evidence["code"] == "guest_login_timeout"
    assert caught.value.evidence["details"]["last_error"]["code"] == "guest_login_unavailable"


def test_wait_uses_guest_terminal_not_host_desktop(tmp_path):
    marker = tmp_path / "result.json"
    marker.write_text("{}")
    SandboxSession().wait(marker, SimpleNamespace(poll=lambda: None), 1)
