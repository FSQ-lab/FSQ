# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import guest_runner as guest
import run as driver
import session_reset as reset
from waa_eval import sha256


@pytest.fixture(autouse=True)
def isolated_processes(monkeypatch):
    monkeypatch.setattr(reset.subprocess, "run", mock.Mock(side_effect=AssertionError("No live subprocess in capability tests")))
    monkeypatch.setattr(reset.subprocess, "Popen", mock.Mock(side_effect=AssertionError("No live subprocess in capability tests")))


@pytest.mark.parametrize("domain", ["notepad", "chrome", "msedge", "windows_calc"])
def test_execution_support_is_independent_of_baseline_support(domain):
    reset.require_execution_support(domain)
    reset.require_execution_support(domain, retained=True)
    assert set(reset.CONTRACTS) == {"notepad", "chrome", "msedge"}
    if domain == "windows_calc":
        with pytest.raises(reset.ResetFailure, match="unsupported_domain"):
            reset.reset_contract(domain)
    else:
        reset.reset_contract(domain)


@pytest.mark.parametrize("domain", ["settings", "file_explorer", "clock", "vlc", "vs_code", "libreoffice_writer", "future_application"])
def test_retained_admission_has_no_domain_allowlist(domain):
    reset.require_execution_support(domain, retained=True)
    with pytest.raises(reset.ResetFailure, match="unsupported_execution_domain"):
        reset.require_execution_support(domain)


def test_calc_stays_retained_only():
    reset.require_execution_support("libreoffice_calc", retained=True)
    for domain, retained in [("settings", False), ("libreoffice_calc", False)]:
        with pytest.raises(reset.ResetFailure, match="unsupported_execution_domain"):
            reset.require_execution_support(domain, retained=retained)


@pytest.mark.parametrize("flag", ["reset_between_cases", "verify_session_reuse"])
def test_guest_calculator_reset_is_rejected_before_runtime_or_process_probe(tmp_path, monkeypatch, flag):
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "HOME", tmp_path)
    with pytest.raises(reset.ResetFailure, match="unsupported_domain"):
        guest.run_app_session({"domain": "windows_calc", flag: True}, tmp_path)
    assert not (tmp_path / "waa_session").exists()


@pytest.mark.parametrize("reset_flag", [None, "reset_between_cases", "verify_session_reuse"])
def test_host_calculator_debug_reaches_session_allocation_but_reset_does_not(tmp_path, monkeypatch, reset_flag):
    args = SimpleNamespace(
        diagnose_applications=False,
        site_packages=[],
        optional_site_packages=[],
        guest_bootstrap=None,
        cases_dir=tmp_path,
        fsq_timeout=1200,
        asset_cache=None,
        allow_case_downloads=False,
    )
    if reset_flag:
        setattr(args, reset_flag, True)
    case = SimpleNamespace(domain="windows_calc", identity=lambda: {"sha256": "fixture"})
    allocation = mock.Mock(side_effect=RuntimeError("mock_session_allocation"))
    monkeypatch.setattr(driver, "SandboxSession", allocation)
    if reset_flag:
        results = driver.execute_application(args, [case], {}, tmp_path)
        assert results[0]["status"] == "blocked_reset"
        assert results[0]["cleanup"] == "no_sandbox_started"
        assert results[0]["errors"][0]["reason"] == "unsupported_domain:windows_calc"
        allocation.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="mock_session_allocation"):
            driver.execute_application(args, [case], {}, tmp_path)
        assert allocation.call_args.kwargs["keep_open"] is True


@pytest.fixture
def calculator_installation(tmp_path, monkeypatch):
    windows = tmp_path / "Windows"
    programs = tmp_path / "Programs"
    package = programs / "WindowsApps" / "Microsoft.WindowsCalculator_fixture"
    package.mkdir(parents=True)
    launcher = windows / "System32" / "calc.exe"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(b"launcher")
    executable = package / "CalculatorApp.exe"
    executable.write_bytes(b"calculator")
    manifest = package / "AppxManifest.xml"
    manifest.write_text('<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"><Applications><Application Executable="CalculatorApp.exe"/></Applications></Package>')
    registration = [{"PackageFamilyName": "Microsoft.WindowsCalculator_8wekyb3d8bbwe", "InstallLocation": str(package)}]
    query = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(registration)))
    monkeypatch.setattr(reset, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setenv("SystemRoot", str(windows))
    monkeypatch.setenv("ProgramFiles", str(programs))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "x86"))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(reset.subprocess, "run", query)
    return SimpleNamespace(launcher=launcher, executable=executable, manifest=manifest, registration=registration, query=query)


def test_calculator_exact_registered_files_and_version_evidence(calculator_installation, monkeypatch):
    installation = calculator_installation
    expected = [installation.launcher, installation.executable]
    assert reset.calculator_program_files() == expected
    command = installation.query.call_args.args[0]
    assert Path(command[0]).is_absolute()
    assert "Get-AppxPackage -Name Microsoft.WindowsCalculator" in command[-1]
    assert installation.query.call_args.kwargs["timeout"] == 30
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetFileVersionInfo=lambda *args: {"FileVersionMS": 1 << 16, "FileVersionLS": 2 << 16}))
    diagnostic = guest.retained_application("windows_calc")
    assert diagnostic["application"] == "windows_calc"
    assert diagnostic["version"] == "1.0.2.0"
    assert [row["exe_sha256"] for row in diagnostic["program_files"]] == [sha256(path) for path in expected]
    assert diagnostic["executable"] == str(installation.executable)


def test_classic_calculator_without_appx_uses_only_exact_system_launcher(calculator_installation):
    installation = calculator_installation
    installation.query.return_value.stdout = "[]"
    assert reset.calculator_program_files() == [installation.launcher]
    installation.launcher.unlink()
    with pytest.raises(reset.ResetFailure, match="calculator_program_file_missing"):
        reset.calculator_program_files()


@pytest.mark.parametrize("change", ["query_failure", "invalid_json", "ambiguous", "family", "outside", "traversal", "missing", "manifest_invalid"])
def test_calculator_identity_failures_never_fall_back(calculator_installation, change):
    installation = calculator_installation
    if change == "query_failure":
        installation.query.return_value.returncode = 1
    elif change == "invalid_json":
        installation.query.return_value.stdout = "not json"
    elif change == "ambiguous":
        installation.query.return_value.stdout = json.dumps(installation.registration * 2)
    elif change in {"family", "outside"}:
        installation.registration[0]["PackageFamilyName" if change == "family" else "InstallLocation"] = "unverified"
        installation.query.return_value.stdout = json.dumps(installation.registration)
    elif change == "traversal":
        installation.manifest.write_text('<Package><Applications><Application Executable="..\\CalculatorApp.exe"/></Applications></Package>')
    elif change == "missing":
        installation.executable.unlink()
    else:
        installation.manifest.write_text("<broken")
    with pytest.raises(reset.ResetFailure, match="calculator_"):
        reset.calculator_program_files()


def test_calculator_package_reparse_path_is_rejected(calculator_installation, monkeypatch):
    monkeypatch.setattr(reset, "is_reparse", lambda path: path == calculator_installation.manifest.parent)
    monkeypatch.setattr(reset, "reparse_evidence", lambda path: {"path": str(path)})
    with pytest.raises(reset.ResetFailure, match="ancestor_reparse"):
        reset.calculator_program_files()


def process(pid, image, *, created=101, user="WDAGUtilityAccount", parents=()):
    return SimpleNamespace(pid=pid, exe=lambda: str(image), name=lambda: Path(image).name, create_time=lambda: created, username=lambda: user, parents=lambda: parents)


@pytest.fixture
def calculator_processes(calculator_installation, monkeypatch):
    controller = process(900, "controller.exe", created=99, parents=(process(899, "parent.exe"),))
    active = []
    stopped = []
    api = SimpleNamespace(Process=lambda pid=None: controller, process_iter=lambda: list(active), NoSuchProcess=LookupError)
    monkeypatch.setitem(sys.modules, "psutil", api)
    monkeypatch.setattr(reset.time, "time", lambda: 100)

    def stop(record, factory):
        stopped.append(record["pid"])
        active.remove(next(item for item in active if item.pid == record["pid"]))

    monkeypatch.setattr(reset, "stop_verified", stop)
    return calculator_installation, active, stopped


@pytest.mark.parametrize("change", ["old_calculator", "old_notepad", "foreign_user", "unverified_image"])
def test_calculator_preflight_preserves_preexisting_and_unverified_apps(calculator_processes, change):
    installation, active, stopped = calculator_processes
    image = installation.executable
    if change == "old_notepad":
        image = installation.launcher.with_name("notepad.exe")
    elif change == "unverified_image":
        image = installation.launcher.parent / "untrusted" / "CalculatorApp.exe"
    active.append(process(1, image, created=99 if change.startswith("old") else 101, user="OtherUser" if change == "foreign_user" else "WDAGUtilityAccount"))
    with pytest.raises(reset.ResetFailure, match="calculator_process_not_owned_fresh_verified"):
        reset.GuestProcesses("windows_calc")
    assert stopped == []


def test_calculator_closes_only_fresh_verified_apps_and_helpers(calculator_processes):
    installation, active, stopped = calculator_processes
    tracker = reset.GuestProcesses("windows_calc")
    active.extend([process(1, installation.executable), process(2, installation.launcher.with_name("notepad.exe")), process(3, r"C:\waa_python\python.exe")])
    active.extend([process(900, installation.executable), process(899, installation.executable)])
    tracker.close()
    assert set(stopped) == {1, 2, 3}
    assert {item.pid for item in active} == {900, 899}
    active.append(process(4, installation.executable, created=99))
    with pytest.raises(reset.ResetFailure, match="calculator_process_not_owned_fresh_verified"):
        tracker.close()
    assert set(stopped) == {1, 2, 3}


def test_calculator_does_not_run_alongside_preexisting_automation(calculator_processes):
    _, active, stopped = calculator_processes
    active.append(process(1, r"C:\waa_python\python.exe", created=99))
    with pytest.raises(reset.ResetFailure, match="preexisting_calculator_or_helpers"):
        reset.GuestProcesses("windows_calc")
    assert stopped == []


def test_calculator_and_packaged_process_still_use_pid_revalidation(monkeypatch):
    image = r"C:\Program Files\WindowsApps\Microsoft.WindowsCalculator_fixture\CalculatorApp.exe"
    current = process(7, image, created=102)
    current.terminate = mock.Mock(side_effect=AssertionError("Reused PID must never be terminated"))
    with pytest.raises(reset.ResetFailure, match="PID_identity_changed"):
        reset.stop_verified({"pid": 7, "created": 101, "image": image}, lambda _: current, guard=lambda: None)
    current.terminate.assert_not_called()
