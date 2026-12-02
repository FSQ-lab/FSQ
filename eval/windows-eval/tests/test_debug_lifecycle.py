# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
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
def test_debug_controller_preserves_app_files_profile_and_final_fsq_home(tmp_path, monkeypatch, failed):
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
            assert preserve_apps, "Debug mode must not close the app"
            calls.append("helper_cleanup")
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
    monkeypatch.setitem(sys.modules, "fsq_agent", SimpleNamespace(__file__=r"C:\fsq_source\fsq_agent\__init__.py"))
    terminal = guest.run_app_session(
        {"domain": "notepad", "cases": entries, "sandbox_id": "owned", "fsq_sources": {}},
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
    assert result["debug_state_preserved"] is True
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


def test_unconfirmed_controller_shutdown_requests_safe_close(tmp_path, monkeypatch):
    import run as driver

    policies = []

    class Session:
        sandbox_id = "owned"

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
            return SimpleNamespace(poll=lambda: 0)

        def wait(self, *args):
            raise TimeoutError("injected controller timeout")

    monkeypatch.setattr(driver, "SandboxSession", Session)
    monkeypatch.setattr(sys, "argv", ["run.py"])
    args = driver.arguments()
    args.site_packages = []
    args.python_base = tmp_path
    with pytest.raises(TimeoutError):
        driver.execute_application(args, driver.CaseSuite(driver.DEFAULT_WAA).select(smoke=True), {}, tmp_path / "session")
    assert policies == [False]
    lifecycle = json.loads((tmp_path / "session/lifecycle.json").read_bytes())
    assert lifecycle["forced_close_reason"] == "guest_controller_exit_unconfirmed"
