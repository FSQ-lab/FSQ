# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest

from session_reset import DEBUG_MODE, RESET_MODE, RESTART_MODE, GuestProcesses
from wsb_driver import SandboxSession


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("keep_open", [False, True])
def test_session_retains_only_owned_guest_on_success_or_failure(fail, keep_open):
    calls = []
    stages = []

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps({"Id": args[2]}) if args[0] == "start" else '{"WindowsSandboxEnvironments":[]}')

    session = SandboxSession(run=run, progress=stages.append, keep_open=keep_open)
    try:
        with session:
            if fail:
                raise ValueError("injected")
    except ValueError:
        assert fail
    assert [args[0] for args in calls] == (["list", "start"] if keep_open else ["list", "start", "stop"])
    assert session.cleanup == ("retained_owned_sandbox" if keep_open else "stopped_owned_sandbox")
    if keep_open:
        assert stages[-1] == "wsb.retained"
        session.close()
        assert calls[-1] == ["stop", "--id", session.sandbox_id, "--raw"]


def test_debug_cleanup_stops_verified_helpers_but_not_target_app(monkeypatch):
    import session_reset

    monkeypatch.setattr(session_reset, "require_guest", lambda: None)
    app = {"pid": 1, "image": r"C:\apps\Notepad.exe"}
    helper = {"pid": 2, "image": r"C:\waa_python\python.exe"}
    remaining = [app, helper]
    processes = GuestProcesses.__new__(GuestProcesses)
    processes.app_images = {app["image"].casefold()}
    processes.psutil = SimpleNamespace(Process=object, NoSuchProcess=LookupError)
    processes.records = lambda: list(remaining)
    monkeypatch.setattr(session_reset, "stop_verified", lambda record, _: remaining.remove(record))
    assert processes.close(preserve_apps=True) == [helper]
    assert remaining == [app]
    assert processes.close() == [app]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("domain", ["notepad", "windows_calc"])
def test_debug_controller_closes_app_but_preserves_profile_and_final_fsq_home(tmp_path, monkeypatch, failed, domain):
    import guest_runner as guest

    home = tmp_path / "guest"
    home.mkdir()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    entries = []
    calls = []
    for name in ("first", "second"):
        entry = {"case_id": name, "sandbox_id": "owned", "case_sha256": name}
        entries.append(entry)
        child = exchange / name
        child.mkdir()
        (child / "request.json").write_text(json.dumps(entry))

    class Processes:
        def __init__(self, domain):
            pass

        def close(self, *, preserve_apps=False):
            assert not preserve_apps, "Every completed case must close its application"
            calls.append("app_and_helper_cleanup")
            return []

    def no_baseline(*args):
        pytest.fail("Debug mode must not capture or restore a baseline")

    def run_case(spec):
        name = spec["case_id"]
        calls.append(name)
        assert not (home / ".fsq").exists()
        (home / ".fsq").mkdir()
        (home / ".fsq" / "state").write_text(name)
        state = home / "application-state"
        if name == "second":
            assert state.read_text() == "first"
        state.write_text(name)
        return {"status": "scored", "score": 0 if failed else 1, "fsq_exit_code": 1 if failed else 0}

    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "SCRATCH", home / "unused")
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "configure_runtime", lambda _: None)
    monkeypatch.setattr(guest, "check_guest_readiness", lambda _: {})
    monkeypatch.setattr(guest, "validate_case_entry", lambda entry, _, **kwargs: {})
    monkeypatch.setattr(guest, "require_case_reset", lambda _: pytest.fail("No reset contract applies to debug tasks"))
    monkeypatch.setattr(guest, "reset_contract", lambda _: pytest.fail("Debug execution must not require baseline support"))
    monkeypatch.setattr(guest, "retained_application", lambda app: {"application": app, "program_files": []})
    monkeypatch.setattr(guest, "prepare_calculator", lambda *args: {"status": "ready"})
    monkeypatch.setitem(sys.modules, "fsq_agent", SimpleNamespace(__file__=r"C:\fsq_source\fsq_agent\__init__.py"))
    terminal = guest.run_app_session(
        {"domain": domain, "cases": entries, "sandbox_id": "owned", "fsq_sources": {}},
        exchange,
        baseline_factory=no_baseline,
        processes_factory=Processes,
        case_runner=run_case,
    )
    last = "first" if failed else "second"
    assert (home / "application-state").read_text() == last
    assert (home / ".fsq/state").read_text() == last
    assert ("second" in calls) is not failed
    assert terminal["session_mode"] == DEBUG_MODE
    assert terminal["status"] == ("stopped" if failed else "completed")
    result = json.loads((exchange / last / "result.json").read_bytes())
    assert result["reset"]["status"] == "not_requested"
    assert result["debug_state_preserved"] is False
    assert result["profile_data_preserved"] is True
    assert result["application_cleanup"] == "closed_verified_app_and_helpers"
    assert result["execution_progress"]["phase"] == "finished"
    status = json.loads((exchange / last / "case-status.json").read_bytes())
    assert status == result["execution_progress"]
    assert [(row["phase"], row["status"]) for row in status["history"]][-3:] == [
        ("cleanup", "running"),
        ("cleanup", "completed"),
        ("finished", "completed"),
    ]
    assert calls.index(last) < max(index for index, call in enumerate(calls) if call == "app_and_helper_cleanup")
    if not failed:
        assert calls.index("first") < calls.index("app_and_helper_cleanup") < calls.index("second")
    if failed:
        assert terminal["reason"] == "debug_failure_preserved"
        assert not (exchange / "second/result.json").exists()
    else:
        assert (home / "waa_session/first/fsq-user-state/state").read_text() == "first"


@pytest.mark.parametrize(
    ("flags", "expected_mode", "expected_closes"),
    [
        ([], DEBUG_MODE, [False]),
        (["--close-sandbox"], DEBUG_MODE, [True]),
        (["--reset-between-cases"], RESET_MODE, [False]),
        (["--restart-sandbox-per-case"], RESTART_MODE, [True, False]),
        (["--restart-sandbox-per-case", "--close-sandbox"], RESTART_MODE, [True, True]),
    ],
)
def test_cli_schedules_reuse_or_fresh_case_sessions_and_separates_debug_reports(tmp_path, monkeypatch, flags, expected_mode, expected_closes):
    import run as driver

    output = tmp_path / "output"
    monkeypatch.setattr(driver, "EVAL_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run.py", "--execute", "--smoke", "--output", str(output), *flags])
    monkeypatch.setattr(driver, "validate_execution", lambda *args: None)
    closes = []
    identities = []

    def execute(args, cases, sources, directory, **kwargs):
        closes.append(kwargs.get("close_on_exit", args.close_sandbox))
        sandbox_id = f"owned-{len(closes)}"
        identities.extend([sandbox_id] * len(cases))
        for case in cases:
            folder = directory / case.task_id
            folder.mkdir(parents=True)
            (folder / "fsq-report.html").write_bytes(b"fixture")
        return [
            {
                "status": "scored",
                "score": 1,
                "case_sha256": case.identity()["sha256"],
                "sandbox_id": sandbox_id,
                "session_mode": expected_mode,
                "fsq_evidence": {"files": [{"kind": "html", "path": "fsq-report.html", "sha256": driver.sha256(directory / case.task_id / "fsq-report.html")}]},
            }
            for case in cases
        ]

    monkeypatch.setattr(driver, "execute_application", execute)
    assert driver.main() == 0
    assert closes == expected_closes
    assert len(set(identities)) == len(expected_closes)
    parent = output / "archive/debug" if expected_mode == DEBUG_MODE else output / "runs"
    report = json.loads(next(parent.glob("*/report.json")).read_bytes())
    assert report["session_mode"] == expected_mode
    assert len(report["results"]) == 2
    for row in report["results"]:
        assert (next(parent.glob("*")) / row["domain"] / row["id"] / "fsq-report.html").read_bytes() == b"fixture"
    if expected_mode == DEBUG_MODE:
        assert not list((output / "runs").glob("*"))
        assert json.loads((output / "summary.json").read_bytes())["recorded_cases"] == 0


def test_retention_rejects_multi_app_before_starting_any_guest():
    import run as driver

    with pytest.raises(ValueError, match="requires one app domain"):
        driver.validate_execution(SimpleNamespace(), {}, {"selected": [{"domain": "notepad"}, {"domain": "chrome"}]})


@pytest.mark.parametrize("options,expected", [([], 1200), (["--fsq-timeout", "1500"], 1500)])
def test_cli_fsq_timeout_default_and_explicit_override(monkeypatch, options, expected):
    import run as driver

    monkeypatch.setattr(sys, "argv", ["run.py", *options])
    args = driver.arguments()
    assert args.fsq_timeout == expected
    assert args.session_timeout == 1800
    assert args.session_timeout > args.fsq_timeout


def test_cli_rejects_conflicting_reset_modes(monkeypatch):
    import run as driver

    monkeypatch.setattr(sys, "argv", ["run.py", "--reset-between-cases", "--restart-sandbox-per-case"])
    with pytest.raises(SystemExit) as caught:
        driver.arguments()
    assert caught.value.code == 2


def test_debug_does_not_claim_full_app_mean():
    from application_reports import application_summary

    app = application_summary("notepad", {"one"}, [{"id": "one", "status": "scored", "score": 1, "attempted": True, "source_report": "debug", "session_mode": DEBUG_MODE}])
    assert app["full_app_mean"] is None
    assert "调试" in app["session_mode_display"]


@pytest.mark.parametrize("verified_failure", [False, True])
def test_controller_failure_closes_only_after_verified_owned_automation_stop_failed(tmp_path, monkeypatch, verified_failure):
    import run as driver

    policies = []

    class Session:
        sandbox_id = "owned"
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
            active = [True]
            return SimpleNamespace(poll=lambda: None if active[0] else 0, terminate=lambda: active.__setitem__(0, False), wait=lambda **kwargs: 0)

        def wait(self, *args):
            raise TimeoutError("injected controller timeout")

    monkeypatch.setattr(driver, "SandboxSession", Session)
    monkeypatch.setattr(
        driver,
        "recover_automation",
        lambda *args: {"status": "stop_failed" if verified_failure else "unverified", "identity_verified": verified_failure, "automation_running": True if verified_failure else None},
    )
    monkeypatch.setattr(sys, "argv", ["run.py"])
    args = driver.arguments()
    args.site_packages = []
    args.python_base = tmp_path
    with pytest.raises(TimeoutError):
        driver.execute_application(args, driver.CaseSuite(driver.DEFAULT_WAA).select(smoke=True), {}, tmp_path / "session")
    assert policies == [not verified_failure]
    lifecycle = json.loads((tmp_path / "session/lifecycle.json").read_bytes())
    if verified_failure:
        assert lifecycle["forced_close_reason"] == "verified_owned_automation_stop_failed"
    else:
        assert "forced_close_reason" not in lifecycle
        assert lifecycle["preserved_reason"] == "failure_does_not_authorize_sandbox_shutdown"


@pytest.mark.parametrize("outcome", ["passed", "failed", "exception", "cleanup_failure", "cleanup_reset_failure"])
@pytest.mark.parametrize("domain", ["chrome", "libreoffice_calc", "windows_calc"])
def test_retained_case_closes_apps_after_case_evidence_and_keeps_profile(tmp_path, monkeypatch, outcome, domain):
    import guest_runner as guest

    home = tmp_path / "home"
    home.mkdir()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    profile = home / "waa-chrome-profile"
    profile.mkdir()
    (profile / "settings").write_text("keep this")
    (home / ".fsq").mkdir()
    (home / ".fsq" / "old-state").write_text("previous")
    calls = []

    class Processes:
        def __init__(self, domain):
            assert domain in {"chrome", "libreoffice_calc", "windows_calc"}

        def close(self, *, preserve_apps=False):
            assert preserve_apps is False
            calls.append("close_app_and_helpers")
            if outcome == "cleanup_failure":
                raise RuntimeError("injected cleanup failure")
            if outcome == "cleanup_reset_failure":
                raise guest.ResetFailure("guest_PID_identity_changed", details={"stage": "identity_revalidation"})
            return [{"pid": 42, "image": "fixture"}]

    def run_case(spec, **kwargs):
        assert kwargs == ({"retained": True} if domain == "libreoffice_calc" else {})
        assert not (home / ".fsq").exists()
        calls.append("execute")
        (exchange / "evidence").write_text("exported before cleanup")
        calls.append("score_and_export")
        if outcome == "exception":
            raise RuntimeError("injected case failure")
        return {"status": "scored", "score": 0 if outcome == "failed" else 1}

    monkeypatch.setattr(guest.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("No real subprocesses in lifecycle tests"))
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "SCRATCH", home / "unused")
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "configure_runtime", lambda _: None)
    monkeypatch.setattr(guest, "validate_case_entry", lambda *args, **kwargs: {})
    monkeypatch.setattr(guest, "prepare_calculator", lambda *args: {"status": "ready"})
    spec = {"domain": domain, "case_id": "one", "case_sha256": "expected", "sandbox_id": "owned", "fsq_sources": {}}
    result = guest.run_retained_case(spec, exchange, case_runner=run_case, processes_factory=Processes, application_probe=lambda _: {"application": domain, "version": "fixture"})
    assert calls == ["execute", "score_and_export", "close_app_and_helpers"]
    assert (exchange / "evidence").read_text() == "exported before cleanup"
    assert (profile / "settings").read_text() == "keep this"
    assert result["sandbox_id"] == "owned"
    assert result["profile_data_preserved"] is True
    assert (guest.Path(result["scratch"]) / "previous-fsq-user-state" / "old-state").read_text() == "previous"
    assert json.loads((exchange / "result.json").read_bytes()) == result
    if outcome in {"cleanup_failure", "cleanup_reset_failure"}:
        assert result["application_cleanup"] == "failed"
        assert result["status"] == "blocked_guest" and result["score"] is None
        if outcome == "cleanup_reset_failure":
            assert result["cleanup_error"] == "guest_PID_identity_changed"
            assert result["cleanup_details"] == {"stage": "identity_revalidation"}
    else:
        assert result["application_cleanup"] == "closed_verified_app_and_helpers"
        assert result["debug_state_preserved"] is False
        assert result["score"] == (None if outcome == "exception" else 0 if outcome == "failed" else 1)


def test_retained_cli_dispatches_to_shared_case_runner(monkeypatch):
    import guest_runner as guest

    calls = []
    path = r"C:\waa_eval_case_deadbeef\request.json"

    class RequestPath(PureWindowsPath):
        def read_bytes(self):
            return b'{"fixture":true}'

    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "Path", RequestPath)
    monkeypatch.setattr(guest, "CONTROL_EXCHANGE", None)
    monkeypatch.setattr(guest, "load_bound_request", lambda request, sandbox_id: {"fixture": True})
    monkeypatch.setattr(guest, "run_retained_case", lambda spec, exchange: calls.append((spec, str(exchange))))
    monkeypatch.setattr(sys, "argv", ["guest_runner.py", "--retained-case", "--request", path, "--sandbox-id", "owned"])
    guest.main()
    assert calls == [({"fixture": True}, r"C:\waa_eval_case_deadbeef")]


@pytest.mark.parametrize("path", [r"C:\Users\guest\request.json", r"C:\waa_eval_case_deadbeef\other.json", r"C:\waa_eval_case_bad\request.json"])
def test_retained_cli_rejects_non_owned_exchange_before_reading(monkeypatch, path):
    import guest_runner as guest

    class RequestPath(PureWindowsPath):
        def read_bytes(self):
            pytest.fail("Unsafe request must not be read")

    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "Path", RequestPath)
    monkeypatch.setattr(sys, "argv", ["guest_runner.py", "--retained-case", "--request", path, "--sandbox-id", "owned"])
    with pytest.raises(ValueError, match="mapped retained-case exchange"):
        guest.main()
