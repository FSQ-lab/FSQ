# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import calculator_setup as setup
import guest_runner as guest
import run as driver
from calculator_artifact import FAMILY_NAME, PACKAGE_NAME, PUBLISHER
from output_layout import write_json
from session_reset import ResetFailure
from waa_eval import sha256


@pytest.fixture(autouse=True)
def no_live_commands(monkeypatch):
    monkeypatch.setattr(setup.subprocess, "run", mock.Mock(side_effect=AssertionError("No live subprocess in preparation tests")))
    monkeypatch.setattr(setup.subprocess, "Popen", mock.Mock(side_effect=AssertionError("No live GUI in preparation tests")))


@pytest.fixture
def preparation(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "require_guest", lambda: None)
    events = []
    package = {"PackageFamilyName": FAMILY_NAME, "InstallLocation": str(tmp_path / "WindowsApps" / "Calculator"), "Version": "1.2.3.4"}
    ready = {"packages": [package], "protocol": True}

    class Processes:
        def __init__(self, domain):
            assert domain == "windows_calc"
            events.append("preflight")

        def close(self):
            events.append("cleanup")
            return []

    monkeypatch.setattr(setup, "GuestProcesses", Processes)
    monkeypatch.setattr(setup, "_registration", lambda **kwargs: ready)
    monkeypatch.setattr(setup, "_register", lambda package: events.append("register"))
    monkeypatch.setattr(setup, "_probe", lambda processes: events.append("window_probe") or {"hwnd": 123, "title": "Calculator", "backend": "uia"})
    monkeypatch.setattr(setup, "load_calculator_artifact", lambda *args, **kwargs: {"version": "1.2.3.4"})
    monkeypatch.setattr(setup, "_install", lambda pin: events.append("install") or {"version": "1.2.3.4"})
    return SimpleNamespace(exchange=tmp_path, events=events, ready=ready)


@pytest.mark.parametrize("mode", ["reused", "registered", "installed"])
def test_prepare_before_case_reuses_registers_or_installs_then_checks_real_window(preparation, monkeypatch, mode):
    fixture = preparation
    spec = {}
    if mode == "registered":
        states = iter([{"packages": fixture.ready["packages"], "protocol": False}, fixture.ready])
    elif mode == "installed":
        states = iter([{"packages": [], "protocol": False}, fixture.ready])
        spec["calculator_artifact_manifest_sha256"] = "a" * 64
    else:
        states = iter([fixture.ready, fixture.ready])
    monkeypatch.setattr(setup, "_registration", lambda **kwargs: next(states))
    result = setup.prepare_calculator(spec, fixture.exchange)
    assert result["status"] == "ready" and result["action"] == mode
    assert fixture.events[-2:] == ["window_probe", "cleanup"]
    assert json.loads((fixture.exchange / "calculator-preparation.json").read_bytes()) == result
    assert ("install" in fixture.events) == (mode == "installed")


def test_re_register_existing_other_user_package_without_download(preparation, monkeypatch):
    fixture = preparation
    calls = []

    def registration(*, all_users=False):
        calls.append(all_users)
        return fixture.ready if all_users or calls == [False, True, False] else {"packages": [], "protocol": False}

    monkeypatch.setattr(setup, "_registration", registration)
    result = setup.prepare_calculator({}, fixture.exchange)
    assert result["action"] == "registered"
    assert calls == [False, True, False]
    assert "register" in fixture.events and "install" not in fixture.events


def test_launcher_file_alone_never_counts_as_ready(preparation, monkeypatch):
    monkeypatch.setattr(setup, "_registration", lambda **kwargs: {"packages": [], "protocol": False})
    with pytest.raises(ResetFailure, match="calculator_install_artifact_required"):
        setup.prepare_calculator({}, preparation.exchange)
    assert preparation.events == ["preflight", "cleanup"]
    record = json.loads((preparation.exchange / "calculator-preparation.json").read_bytes())
    assert record["status"] == "blocked"
    assert record["cleanup"] == "closed_verified_probe_processes"


def test_existing_app_is_never_closed_or_replaced(preparation, monkeypatch):
    def blocked(_):
        raise ResetFailure("preexisting_calculator_or_helpers")

    monkeypatch.setattr(setup, "GuestProcesses", blocked)
    with pytest.raises(ResetFailure, match="preexisting_calculator_or_helpers"):
        setup.prepare_calculator({}, preparation.exchange)
    assert preparation.events == []
    assert json.loads((preparation.exchange / "calculator-preparation.json").read_bytes())["cleanup"] == "not_attempted"


@pytest.mark.parametrize("failure", ["calculator_readiness_window_missing", "calculator_registration_not_ready"])
def test_unready_application_blocks_without_case_or_success_fallback(preparation, monkeypatch, failure):
    if failure == "calculator_readiness_window_missing":
        monkeypatch.setattr(setup, "_probe", mock.Mock(side_effect=ResetFailure(failure)))
    else:
        states = iter([preparation.ready, {"packages": [], "protocol": False}])
        monkeypatch.setattr(setup, "_registration", lambda **kwargs: next(states))
    with pytest.raises(ResetFailure, match=failure):
        setup.prepare_calculator({}, preparation.exchange)
    assert preparation.events[-1] == "cleanup"
    assert json.loads((preparation.exchange / "calculator-preparation.json").read_bytes())["status"] == "blocked"


def test_pinned_version_does_not_replace_an_existing_different_version(preparation, monkeypatch):
    monkeypatch.setattr(setup, "load_calculator_artifact", lambda *args, **kwargs: {"version": "9.0.0.0"})
    with pytest.raises(ResetFailure, match="existing_version_differs"):
        setup.prepare_calculator({"calculator_artifact_manifest_sha256": "a" * 64}, preparation.exchange)
    assert preparation.events == ["preflight", "cleanup"]


def test_cleanup_failure_cannot_publish_ready(preparation, monkeypatch):
    class Processes:
        def __init__(self, domain):
            pass

        def close(self):
            raise RuntimeError("fixture failure")

    monkeypatch.setattr(setup, "GuestProcesses", Processes)
    with pytest.raises(ResetFailure, match="calculator_probe_cleanup_failed"):
        setup.prepare_calculator({}, preparation.exchange)
    record = json.loads((preparation.exchange / "calculator-preparation.json").read_bytes())
    assert record["status"] == "blocked" and record["cleanup"] == "failed"


def test_install_copies_verifies_and_uses_guest_user_deployment(tmp_path, monkeypatch):
    monkeypatch.setattr(setup, "require_guest", lambda: None)
    source = tmp_path / "shared"
    source.mkdir()
    files = []
    for name in ["Calculator.msixbundle", "Framework.appx"]:
        (source / name).write_bytes(name.encode())
        files.append({"path": name, "sha256": sha256(source / name)})
    manifest = {"version": "1.2.3.4", "main": files[0]["path"], "dependencies": [files[1]["path"]], "files": files}
    monkeypatch.setattr(setup, "GUEST_ARTIFACT", source)
    monkeypatch.setattr(setup, "load_calculator_artifact", lambda path, **kwargs: manifest)
    calls = []

    def signatures(paths):
        assert len(paths) == 2 and all(path.parent != source and path.is_file() for path in paths)
        calls.append("signatures")

    def powershell(operation, command):
        assert operation == "install_current_user"
        assert "Add-AppxPackage -Path" in command and "-DependencyPath" in command
        assert "-AllUsers" not in command and "-ForceApplicationShutdown" not in command
        calls.append("install")
        return {"installed": True}

    monkeypatch.setattr(setup, "verify_signatures", signatures)
    monkeypatch.setattr(setup, "_powershell", powershell)
    assert setup._install("a" * 64)["version"] == "1.2.3.4"
    assert calls == ["signatures", "install"]


def test_registration_command_targets_existing_manifest_for_current_user(tmp_path, monkeypatch):
    directory = tmp_path / "Calculator"
    directory.mkdir()
    manifest = directory / "AppxManifest.xml"
    manifest.write_text(f'<Package><Identity Name="{PACKAGE_NAME}" Publisher="{PUBLISHER}" Version="1.2.3.4"/></Package>')
    calls = []
    monkeypatch.setattr(setup, "_powershell", lambda operation, command: calls.append((operation, command)))
    setup._register({"InstallLocation": str(directory), "Version": "1.2.3.4"})
    assert calls[0][0] == "register_current_user"
    assert "-DisableDevelopmentMode -Register" in calls[0][1]
    assert "-AllUsers" not in calls[0][1]


def test_host_guard_blocks_deployment_before_subprocess(monkeypatch):
    monkeypatch.setattr(setup, "require_guest", mock.Mock(side_effect=RuntimeError("guest_only")))
    with pytest.raises(RuntimeError, match="guest_only"):
        setup._powershell("fixture", "Add-AppxPackage")
    setup.subprocess.run.assert_not_called()


def test_probe_requires_actual_unique_ready_window(tmp_path, monkeypatch):
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    launch = mock.Mock()
    monkeypatch.setattr(setup.subprocess, "Popen", launch)
    monkeypatch.setattr(setup.time, "monotonic", mock.Mock(side_effect=[0, 31]))
    monkeypatch.setattr(setup, "_windows", lambda _: [])
    with pytest.raises(ResetFailure, match="readiness_window_missing"):
        setup._probe(object())
    assert Path(launch.call_args.args[0][0]).name == "calc.exe"
    monkeypatch.setattr(setup.time, "monotonic", lambda: 0)
    windows = iter([[], [{"hwnd": 1}, {"hwnd": 2}]])
    monkeypatch.setattr(setup, "_windows", lambda _: next(windows))
    with pytest.raises(ResetFailure, match="readiness_window_ambiguous"):
        setup._probe(object())


def test_uia_readiness_accepts_frame_host_pid_but_cleanup_authority_stays_separate(monkeypatch):
    monkeypatch.setattr(setup, "require_guest", lambda: None)
    window = SimpleNamespace(handle=123, process_id=lambda: 77, window_text=lambda: "Calculator")

    def windows(**kwargs):
        assert kwargs["control_type"] == "Window"
        assert kwargs["visible_only"] and kwargs["enabled_only"]
        return [window]

    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=lambda **kwargs: SimpleNamespace(windows=windows)))
    processes = SimpleNamespace(records=mock.Mock(return_value=[{"pid": 1, "image": "CalculatorApp.exe"}]))
    assert setup._windows(processes) == [{"hwnd": 123, "pid": 77, "title": "Calculator", "backend": "uia"}]
    processes.records.assert_called_once()


def test_retained_preparation_failure_never_starts_case_or_changes_fsq_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".fsq").mkdir(parents=True)
    (home / ".fsq" / "previous").write_text("preserved")
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "SCRATCH", home)
    monkeypatch.setattr(guest, "configure_runtime", lambda spec: None)
    monkeypatch.setattr(guest, "validate_case_entry", lambda *args, **kwargs: {})

    def blocked(spec, directory):
        write_json(directory / "calculator-preparation.json", {"status": "blocked", "code": "calculator_install_artifact_required"})
        raise ResetFailure("calculator_install_artifact_required")

    monkeypatch.setattr(guest, "prepare_calculator", blocked)
    forbidden = mock.Mock(side_effect=AssertionError("No case or tracker after failed preparation"))
    result = guest.run_retained_case(
        {"domain": "windows_calc", "case_id": "one", "case_sha256": "fixture", "sandbox_id": "owned", "fsq_sources": {}},
        exchange,
        case_runner=forbidden,
        processes_factory=forbidden,
        application_probe=forbidden,
    )
    forbidden.assert_not_called()
    assert result["status"] == "blocked_guest" and result["score"] is None
    assert result["calculator_preparation"]["code"] == "calculator_install_artifact_required"
    assert (home / ".fsq" / "previous").read_text() == "preserved"


@pytest.mark.parametrize("cleanup", ["not_attempted", "failed"])
def test_session_preparation_failure_blocks_case_and_propagates_unconfirmed_cleanup(tmp_path, monkeypatch, cleanup):
    home = tmp_path / "home"
    home.mkdir()
    exchange = tmp_path / "exchange"
    child = exchange / "one"
    child.mkdir(parents=True)
    entry = {"case_id": "one", "case_sha256": "fixture", "sandbox_id": "owned"}
    write_json(child / "request.json", entry)
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "SCRATCH", home)
    monkeypatch.setattr(guest, "configure_runtime", lambda spec: None)
    monkeypatch.setattr(guest, "validate_case_entry", lambda *args, **kwargs: {})
    monkeypatch.setitem(sys.modules, "fsq_agent", SimpleNamespace(__file__=r"C:\fsq_source\fsq_agent\__init__.py"))

    def blocked(spec, directory):
        write_json(directory / "calculator-preparation.json", {"status": "blocked", "code": "fixture", "cleanup": cleanup})
        raise ResetFailure("fixture")

    monkeypatch.setattr(guest, "prepare_calculator", blocked)
    forbidden = mock.Mock(side_effect=AssertionError("No case or tracker after failed preparation"))
    terminal = guest.run_app_session(
        {"domain": "windows_calc", "cases": [entry], "sandbox_id": "owned", "fsq_sources": {}},
        exchange,
        case_runner=forbidden,
        processes_factory=forbidden,
    )
    forbidden.assert_not_called()
    assert terminal["reason"] == ("process_cleanup_failed" if cleanup == "failed" else "blocked_guest")
    result = json.loads((child / "result.json").read_bytes())
    assert result["score"] is None and result["calculator_preparation"]["cleanup"] == cleanup


@pytest.mark.parametrize(
    "options",
    [["--download-calculator"], ["--download-calculator", "--execute", "--diagnose-applications"], ["--accept-calculator-package-agreements", "--execute"]],
)
def test_downloading_requires_explicit_real_execution_not_inventory(monkeypatch, options):
    monkeypatch.setattr(sys, "argv", ["run.py", *options])
    with pytest.raises(SystemExit) as caught:
        driver.arguments()
    assert caught.value.code == 2
