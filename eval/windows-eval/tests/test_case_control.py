# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from types import SimpleNamespace
from unittest import mock

import pytest

import case_control as control
import guest_runner as guest
import retained_case
import run as driver
from output_layout import read_json, write_json
from session_reset import ResetFailure
from wsb_driver import SandboxSession

SID = "f80b2e19-8ee1-4dff-ada7-6956bbe1599e"
OLD_SID = "1d24a61d-bfea-41ea-b3f6-115ef6e0339c"


@pytest.fixture(autouse=True)
def no_live_operations(monkeypatch):
    monkeypatch.setattr(control.subprocess, "Popen", mock.Mock(side_effect=AssertionError("No live process")))
    monkeypatch.setattr(control.subprocess, "run", mock.Mock(side_effect=AssertionError("No live subprocess")))


def bound(tmp_path):
    return control.publish_request(tmp_path, {"sandbox_id": SID, "case_id": "one", "case_sha256": "source"}, SID)


def test_old_session_request_is_rejected_before_publication(tmp_path):
    with pytest.raises(control.RequestIdentityError):
        control.publish_request(tmp_path, {"sandbox_id": OLD_SID}, SID)
    with pytest.raises(control.RequestIdentityError):
        control.publish_request(tmp_path, {"sandbox_id": SID, "cases": [{"sandbox_id": OLD_SID}]}, SID)
    assert not (tmp_path / "request.json").exists()


def test_request_binding_is_fresh_and_detects_copied_or_changed_request(tmp_path):
    first = bound(tmp_path)
    second = bound(tmp_path)
    assert first["request_id"] != second["request_id"]
    assert control.load_bound_request(tmp_path / "request.json", SID) == second
    with pytest.raises(control.RequestIdentityError):
        control.load_bound_request(tmp_path / "request.json", OLD_SID)
    write_json(tmp_path / "request.json", dict(second, case_id="changed"))
    with pytest.raises(control.RequestIdentityError):
        control.load_bound_request(tmp_path / "request.json", SID)


def test_waits_for_final_guest_write_before_terminal_identity_check(tmp_path):
    request = bound(tmp_path)
    path = tmp_path / "result.json"
    write_json(path, {"status": "intermediate"})
    result = dict(request, id="one", status="scored", score=1)

    def finish(**kwargs):
        write_json(path, result)
        return 0

    session = SimpleNamespace(wait=lambda *args: None)
    process = SimpleNamespace(wait=finish)
    assert control.finish_controller(session, path, process, 1800, request, case=True) == result


def test_metadata_mismatch_is_not_vm_shutdown_authority(tmp_path):
    request = bound(tmp_path)
    path = tmp_path / "result.json"
    write_json(path, dict(request, sandbox_id=OLD_SID))
    session = SimpleNamespace(wait=lambda *args: None, close=mock.Mock())
    with pytest.raises(control.RequestIdentityError):
        control.finish_controller(session, path, SimpleNamespace(wait=lambda **kwargs: 0), 1800, request)
    session.close.assert_not_called()


@pytest.mark.parametrize("explicit_close", [False, True])
def test_owned_host_preserves_sandbox_on_terminal_id_mismatch(retained_inputs, monkeypatch, explicit_close):
    args, case, root = retained_inputs
    args.guest_bootstrap = args.notepad_artifact = args.chrome_artifact = args.dll_dir = None
    args.close_sandbox = explicit_close
    directory = root / "metadata-failure"
    policies = []

    class Session:
        sandbox_id = SID
        created = True
        borrowed = False

        def __init__(self, *, keep_open, progress):
            self.keep_open = keep_open

        def __enter__(self):
            return self

        def __exit__(self, *args):
            policies.append(self.keep_open)

        def share(self, *args, **kwargs):
            pass

        def connect(self):
            pass

        def exec(self, *args, **kwargs):
            pass

        def launch(self, *args, **kwargs):
            return SimpleNamespace(poll=lambda: 0, wait=lambda **kwargs: 0)

        def wait(self, marker, process, timeout):
            request = read_json(marker.with_name("request.json"))
            write_json(marker, {"sandbox_id": OLD_SID, "request_id": request["request_id"]})

    recovery = mock.Mock(side_effect=AssertionError("An exited controller metadata error needs no process termination"))
    monkeypatch.setattr(driver, "SandboxSession", Session)
    monkeypatch.setattr(driver, "recover_automation", recovery)
    with pytest.raises(control.RequestIdentityError):
        driver.execute_application(args, [case], {}, directory)
    assert policies == [True]
    recovery.assert_not_called()
    assert "forced_close_reason" not in read_json(directory / "lifecycle.json")


@pytest.mark.parametrize(
    "created,borrowed,status,verified,running,expected",
    [
        (True, False, "stop_failed", True, True, True),
        (False, False, "stop_failed", True, True, False),
        (True, True, "stop_failed", True, True, False),
        (True, False, "unverified", True, True, False),
        (True, False, "stop_failed", False, True, False),
        (True, False, "stop_failed", True, None, False),
        (True, False, "stopped", True, False, False),
    ],
)
def test_emergency_close_requires_proven_owner_and_failed_active_automation_stop(created, borrowed, status, verified, running, expected):
    session = SimpleNamespace(created=created, borrowed=borrowed)
    assert control.may_emergency_close(session, {"status": status, "identity_verified": verified, "automation_running": running}) is expected


def test_attach_does_not_create_or_gain_shutdown_authority():
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps({"WindowsSandboxEnvironments": [{"Id": SID}]}))

    session = SandboxSession.attach(SID, run=run)
    assert session.borrowed and not session.created
    session.start_attempted = True  # Even an accidental flag cannot authorize stop.
    session.close()
    with pytest.raises(RuntimeError, match="creation path"):
        session.__enter__()
    assert calls == [["list", "--raw"]]


def test_attach_rejects_wrong_session_without_stopping_or_starting():
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps({"WindowsSandboxEnvironments": [{"Id": OLD_SID}]}))

    with pytest.raises(Exception, match="retained_identity_unconfirmed"):
        SandboxSession.attach(SID, run=run)
    assert calls == [["list", "--raw"]]


def process(pid, image, created, *, parent=10, user="WDAGUtilityAccount", children=()):
    return SimpleNamespace(pid=pid, exe=lambda: image, create_time=lambda: created, username=lambda: user, ppid=lambda: parent, children=lambda **kwargs: list(children))


@pytest.fixture
def automation(tmp_path, monkeypatch):
    spec = bound(tmp_path)
    spec["guest_sites"] = [r"C:\waa_site_0"]
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    node = process(12, r"C:\waa_site_0\playwright\driver\node.exe", 102, parent=11)
    gui = process(13, r"C:\Program Files\Paint\mspaint.exe", 103, parent=11)
    cli = process(11, r"C:\waa_python\python.exe", 101, children=(node, gui))
    active = {11: cli, 12: node, 13: gui}

    class Gone(Exception):
        pass

    def lookup(pid):
        if pid not in active:
            raise Gone()
        return active[pid]

    api = SimpleNamespace(Process=lookup, NoSuchProcess=Gone, Error=OSError)
    monkeypatch.setitem(sys.modules, "psutil", api)
    monkeypatch.setattr(control, "require_guest", lambda: None)
    write_json(
        tmp_path / "automation-owner.json",
        {"sandbox_id": SID, "request_id": spec["request_id"], "controller": {"pid": 10, "created": 100, "image": r"C:\waa_python\python.exe"}, "cli": control.process_record(cli)},
    )
    stopped = []

    def stop(record, factory):
        assert control.process_record(factory(record["pid"])) == record
        stopped.append(record["pid"])
        del active[record["pid"]]

    monkeypatch.setattr(control, "stop_verified", stop)
    return spec, active, stopped


def test_cancellation_stops_only_bound_cli_and_verified_descendant_helpers(tmp_path, automation):
    spec, active, stopped = automation
    result = control.stop_automation(spec, tmp_path)
    assert result["status"] == "stopped" and result["automation_running"] is False
    assert stopped == [11, 12]
    assert set(active) == {13}  # No application or frame-host termination.
    assert control.cancellation_requested(spec, tmp_path)
    assert read_json(tmp_path / ("automation-stop-" + spec["request_id"] + "-" + result["stop_attempt_id"] + ".json")) == result


def test_reused_cli_pid_cannot_be_cancelled(tmp_path, automation):
    spec, active, stopped = automation
    active[11] = process(11, r"C:\waa_python\python.exe", 999)
    result = control.stop_automation(spec, tmp_path)
    assert result["status"] == "identity_unverified"
    assert not result["identity_verified"] and stopped == []


def test_owned_stop_failure_requires_still_matching_active_process(tmp_path, automation, monkeypatch):
    spec, active, _ = automation
    monkeypatch.setattr(control, "stop_verified", mock.Mock(side_effect=OSError("fixture")))
    result = control.stop_automation(spec, tmp_path)
    assert result["status"] == "stop_failed"
    assert result["identity_verified"] and result["automation_running"]
    assert set(active) == {11, 12, 13}


def test_unattempted_child_does_not_authorize_shutdown_when_failed_parent_is_gone(tmp_path, automation, monkeypatch):
    spec, active, _ = automation

    def disappeared(record, factory):
        del active[record["pid"]]
        raise OSError("fixture: parent disappeared during wait")

    monkeypatch.setattr(control, "stop_verified", disappeared)
    result = control.stop_automation(spec, tmp_path)
    assert 12 in active
    assert result["status"] == "unverified"
    assert not control.may_emergency_close(SimpleNamespace(created=True), result)


def test_identity_change_during_stop_is_not_shutdown_authority(tmp_path, automation, monkeypatch):
    spec, _, _ = automation
    monkeypatch.setattr(control, "stop_verified", mock.Mock(side_effect=ResetFailure("guest_PID_identity_changed")))
    result = control.stop_automation(spec, tmp_path)
    assert result["status"] == "identity_unverified"
    assert not control.may_emergency_close(SimpleNamespace(created=True), result)


def test_unknown_helper_image_is_not_treated_as_stopped_automation(tmp_path, automation):
    spec, active, stopped = automation
    active[11].children = lambda **kwargs: [process(14, r"C:\Unverified\node.exe", 102, parent=11)]
    result = control.stop_automation(spec, tmp_path)
    assert result["status"] == "identity_unverified" and stopped == []


def test_missing_stop_ack_and_invalid_binding_never_authorize_vm_close(tmp_path):
    request = bound(tmp_path)
    write_json(
        tmp_path / ("automation-stop-" + request["request_id"] + ".json"),
        dict(request, status="stop_failed", identity_verified=True, automation_running=True),
    )
    session = SimpleNamespace(sandbox_id=SID, created=True, exec=mock.Mock())
    result = control.recover_automation(session, tmp_path, request, r"C:\waa_exchange")
    assert result["status"] == "unverified"
    assert not control.may_emergency_close(session, result)
    session.exec.reset_mock()
    write_json(tmp_path / "request.json", dict(request, sandbox_id=OLD_SID))
    result = control.recover_automation(session, tmp_path, request, r"C:\waa_exchange")
    session.exec.assert_not_called()
    assert not control.may_emergency_close(session, result)


def test_stale_stop_attempt_cannot_authorize_shutdown(tmp_path):
    request = bound(tmp_path)

    def execute(command, **kwargs):
        attempt = command.split("--stop-attempt-id ", 1)[1].split()[0]
        write_json(
            tmp_path / ("automation-stop-" + request["request_id"] + "-" + attempt + ".json"),
            dict(request, stop_attempt_id="b" * 32, status="stop_failed", identity_verified=True, automation_running=True),
        )

    session = SimpleNamespace(sandbox_id=SID, created=True, exec=execute)
    result = control.recover_automation(session, tmp_path, request, r"C:\waa_exchange")
    assert result["status"] == "unverified"
    assert not control.may_emergency_close(session, result)


def test_automation_registration_binds_exact_launcher_and_parent(tmp_path, automation, monkeypatch):
    spec, active, _ = automation
    controller = process(10, r"C:\waa_python\python.exe", 100, parent=9)
    api = sys.modules["psutil"]
    lookup = api.Process
    api.Process = lambda pid=None: controller if pid is None else lookup(pid)
    monkeypatch.setattr(control.os, "getpid", lambda: 10)
    control.register_automation(spec, tmp_path, SimpleNamespace(pid=11))
    owner = read_json(tmp_path / "automation-owner.json")
    assert owner["cli"] == control.process_record(active[11])
    assert owner["request_id"] == spec["request_id"] and owner["controller"]["pid"] == 10
    active[11].ppid = lambda: 999
    with pytest.raises(ResetFailure, match="launcher_identity_unverified"):
        control.register_automation(spec, tmp_path, SimpleNamespace(pid=11))


@pytest.fixture
def retained_inputs(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    eval_root = root / "eval" / "windows-eval"
    eval_root.mkdir(parents=True)
    catalogue = root / "fsq_agent" / "config" / "applications.windows.yaml"
    catalogue.parent.mkdir(parents=True)
    catalogue.write_text("fixture")
    monkeypatch.setattr(retained_case, "EVAL_ROOT", eval_root)
    examples = root / "WAA" / "src" / "win-arena-container" / "client" / "evaluation_examples_windows"
    source = examples / "examples" / "notepad" / "one.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}")
    python = root / "python"
    python.mkdir()
    (python / "python.exe").write_bytes(b"fixture")
    snapshot = root / "snapshot"
    snapshot.mkdir()
    (snapshot / "config.yaml").write_text("PRIVATE_CONFIG_CONTENT")
    args = SimpleNamespace(
        waa_repo=root / "WAA",
        site_packages=[root / "site"],
        optional_site_packages=[],
        python_base=python,
        fsq_config_snapshot=snapshot,
        fsq_timeout=1200,
        session_timeout=1800,
        asset_cache=None,
        allow_case_downloads=False,
        diagnose_applications=False,
        retained_sandbox_id=SID,
    )
    case = SimpleNamespace(domain="notepad", task_id="one", path=source, identity=lambda: {"sha256": "case-source"})
    return args, case, eval_root


def test_retained_builder_uses_current_session_not_old_request_or_credentials(retained_inputs):
    args, case, _ = retained_inputs
    request = retained_case.build_request(args, case, {"source.py": "hash"}, SID)
    assert request["sandbox_id"] == SID and request["case_id"] == case.task_id
    assert request["fsq_timeout"] == 1200
    assert "PRIVATE_CONFIG_CONTENT" not in json.dumps(request)
    assert "request_id" not in request  # A fresh nonce is assigned only when publishing.


@pytest.mark.parametrize("wrong_id", [False, True])
def test_fixed_retained_entry_preserves_vm_on_success_or_identity_failure(retained_inputs, monkeypatch, wrong_id):
    args, case, root = retained_inputs
    directory = root / "output" / "notepad"
    calls = []

    class Session:
        sandbox_id = SID
        created = False
        borrowed = True

        def share(self, folder, guest, **kwargs):
            assert kwargs["writable"] is True
            calls.append("share")

        def launch(self, command, **kwargs):
            request = control.load_bound_request(directory / "one" / "request.json", SID)
            assert SID in command and "--retained-case" in command
            assert request["sandbox_id"] != OLD_SID
            calls.append("launch")
            return SimpleNamespace(poll=lambda: 0, wait=lambda **kwargs: 0)

        def wait(self, marker, process, timeout):
            request = read_json(marker.with_name("request.json"))
            write_json(marker, dict(request, id="one", sandbox_id=OLD_SID if wrong_id else SID, status="scored", score=1, application_cleanup="closed_verified_app_and_helpers"))

        def close(self):
            pytest.fail("No retained path may stop the VM")

    monkeypatch.setattr(retained_case.SandboxSession, "attach", lambda sandbox_id: Session())
    if wrong_id:
        with pytest.raises(control.RequestIdentityError):
            retained_case.execute_retained_case(args, case, {}, directory)
    else:
        result = retained_case.execute_retained_case(args, case, {}, directory)[0]
        assert result["score"] == 1 and result["cleanup"] == "retained_borrowed_sandbox"
    assert calls == ["share", "launch"]


@pytest.mark.parametrize("flags", [["--close-sandbox"], ["--reset-between-cases"], ["--restart-sandbox-per-case"]])
def test_retained_cli_rejects_vm_ownership_or_reset_promotion(monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", ["run.py", "--execute", "--retained-sandbox-id", SID, *flags])
    with pytest.raises(SystemExit) as caught:
        driver.arguments()
    assert caught.value.code == 2


def test_guest_cli_checks_independent_current_id_before_case_dispatch(monkeypatch):
    from pathlib import PureWindowsPath

    blocked = mock.Mock(side_effect=control.RequestIdentityError("old Sandbox ID"))
    dispatch = mock.Mock(side_effect=AssertionError("No guest task on a mismatched request"))
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "Path", PureWindowsPath)
    monkeypatch.setattr(guest, "load_bound_request", blocked)
    monkeypatch.setattr(guest, "run_retained_case", dispatch)
    monkeypatch.setattr(sys, "argv", ["guest_runner.py", "--retained-case", "--request", r"C:\waa_eval_case_deadbeef\request.json", "--sandbox-id", SID])
    with pytest.raises(control.RequestIdentityError):
        guest.main()
    assert blocked.call_args.args[1] == SID
    dispatch.assert_not_called()


@pytest.mark.parametrize("stage", ["before_start", "after_export"])
def test_cancelled_guest_case_never_evaluates_or_launches_further_work(tmp_path, monkeypatch, stage):
    source = tmp_path / "source.json"
    source.write_text(
        json.dumps(
            {
                "id": "one",
                "instruction": "Test goal",
                "related_apps": ["notepad"],
                "config": [],
                "evaluator": {"func": "exact_match", "result": {"type": "rule", "rules": {"expected": "x"}}, "expected": {"type": "rule", "rules": {"expected": "x"}}},
            }
        )
    )
    spec = {
        "case_relative": source.name,
        "case_sha256": retained_case.sha256(source),
        "domain": "notepad",
        "has_assets": False,
        "allow_case_downloads": False,
        "request_id": "a" * 32,
        "sandbox_id": SID,
        "fsq_timeout": 10,
    }

    def cancel():
        write_json(tmp_path / ("cancel-" + spec["request_id"] + ".json"), {"sandbox_id": SID, "request_id": spec["request_id"]})

    if stage == "before_start":
        cancel()
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "EXCHANGE", tmp_path)
    monkeypatch.setattr(guest, "CONTROL_EXCHANGE", tmp_path)
    monkeypatch.setattr(guest, "SCRATCH", tmp_path)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    monkeypatch.setattr(guest, "_CASE_PROGRESS", None)
    monkeypatch.setattr(guest, "check_guest_readiness", lambda path: {"status": "ready"})
    monkeypatch.setattr(guest, "stage_guest_configuration", lambda *args: None)
    monkeypatch.setattr(guest.Path, "samefile", lambda *args: True)
    monkeypatch.setattr(guest.time, "sleep", lambda delay: None)
    monkeypatch.setattr(guest, "NativeEnvironment", lambda *args, **kwargs: SimpleNamespace(setup=lambda steps: None, close=lambda: None))
    evaluate = mock.Mock(side_effect=AssertionError("No grading after host cancellation"))
    monkeypatch.setattr(guest, "evaluate", evaluate)
    if stage == "after_export":

        def launch(command, **kwargs):
            kwargs["stdout"].write("{}")
            return SimpleNamespace(pid=99, returncode=0, wait=lambda **kwargs: None)

        def export(*args):
            cancel()
            return {"status": "exported", "files": []}

        monkeypatch.setattr(guest.subprocess, "Popen", mock.Mock(side_effect=launch))
        monkeypatch.setattr(guest, "register_automation", lambda *args: None)
        monkeypatch.setattr(guest, "project_cli", lambda text: {"run_id": "fixture"})
        monkeypatch.setattr(guest, "export_run_evidence", export)
    result = guest.run_case(spec)
    assert result["status"] == "cancelled" and result["score"] is None
    evaluate.assert_not_called()
    assert control.subprocess.Popen.call_count == (0 if stage == "before_start" else 1)
