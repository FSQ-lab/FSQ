# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from test_calc_retained import fake_process

import guest_runner as guest
import session_reset as reset
from waa_eval import sha256


@pytest.fixture
def paint_installation(tmp_path, monkeypatch):
    directory = tmp_path / "WindowsApps" / "Microsoft.Paint_fixture"
    executable = directory / "PaintApp" / "mspaint.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"paint fixture")
    manifest = directory / "AppxManifest.xml"
    manifest.write_text('<Package><Applications><Application Executable="PaintApp\\mspaint.exe"/></Applications></Package>')
    registration = [{"PackageFamilyName": "Microsoft.Paint_8wekyb3d8bbwe", "InstallLocation": str(directory)}]
    query = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(registration)))
    monkeypatch.setattr(reset, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(reset.subprocess, "run", query)
    monkeypatch.setattr(reset.subprocess, "Popen", mock.Mock(side_effect=AssertionError("No live GUI in Paint tests")))
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "x86"))
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    monkeypatch.setenv("PYTHONPATH", "")
    return SimpleNamespace(executable=executable, manifest=manifest, registration=registration, query=query)


def test_paint_requires_registered_exact_executable_and_records_actual_version(paint_installation, monkeypatch):
    installation = paint_installation
    assert reset.paint_program_files() == [installation.executable]
    assert "Get-AppxPackage -Name Microsoft.Paint " in installation.query.call_args.args[0][-1]
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetFileVersionInfo=lambda *args: {"FileVersionMS": (11 << 16) | 2609, "FileVersionLS": 441 << 16}))
    diagnostic = guest.retained_application("microsoft_paint")
    assert diagnostic["version"] == "11.2609.441.0"
    assert diagnostic["executable"] == str(installation.executable)
    assert diagnostic["exe_sha256"] == sha256(installation.executable)


@pytest.mark.parametrize("change", ["absent", "family", "outside", "executable", "missing", "query"])
def test_paint_program_identity_does_not_fall_back(paint_installation, change):
    installation = paint_installation
    if change == "absent":
        installation.query.return_value.stdout = "[]"
    elif change == "family":
        installation.registration[0]["PackageFamilyName"] = "Unverified.Paint"
        installation.query.return_value.stdout = json.dumps(installation.registration)
    elif change == "outside":
        installation.registration[0]["InstallLocation"] = str(installation.executable.anchor)
        installation.query.return_value.stdout = json.dumps(installation.registration)
    elif change == "executable":
        installation.manifest.write_text('<Package><Applications><Application Executable="..\\mspaint.exe"/></Applications></Package>')
    elif change == "missing":
        installation.executable.unlink()
    else:
        installation.query.return_value.returncode = 5
    with pytest.raises(reset.ResetFailure, match="paint_"):
        reset.paint_program_files()


@pytest.mark.parametrize("retained,case_id,accepted", [(True, reset.PAINT_SAVE_CASE, True), (False, reset.PAINT_SAVE_CASE, False), (True, "other-paint-case", False)])
def test_only_paint_save_case_has_retained_execution_authority(tmp_path, monkeypatch, retained, case_id, accepted):
    path = tmp_path / "examples" / "microsoft_paint" / (case_id + ".json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": case_id, "related_apps": ["microsoft_paint"]}))
    monkeypatch.setattr(guest, "CASES", tmp_path)
    entry = {"case_id": case_id, "case_relative": str(path.relative_to(tmp_path)), "case_sha256": sha256(path)}
    if accepted:
        assert guest.validate_case_entry(entry, "microsoft_paint", retained=True)["id"] == case_id
    else:
        with pytest.raises(reset.ResetFailure, match="paint_requires_supported_retained_case"):
            guest.validate_case_entry(entry, "microsoft_paint", retained=retained)
    with pytest.raises(reset.ResetFailure, match="unsupported_domain"):
        reset.reset_contract("microsoft_paint")
    with pytest.raises(reset.ResetFailure, match="unsupported_execution_domain"):
        reset.require_execution_support("microsoft_paint")
    reset.require_execution_support("microsoft_paint", retained=True)


@pytest.fixture
def paint_processes(paint_installation, monkeypatch):
    active = []
    stopped = []
    controller = fake_process(900, "controller.exe", created=99, parents=(fake_process(899, "parent.exe"),))
    api = SimpleNamespace(Process=lambda pid=None: controller, process_iter=lambda: list(active), NoSuchProcess=LookupError)
    monkeypatch.setitem(sys.modules, "psutil", api)
    monkeypatch.setattr(reset.time, "time", lambda: 100)

    def stop(record, factory):
        stopped.append(record["pid"])
        active.remove(next(item for item in active if item.pid == record["pid"]))

    monkeypatch.setattr(reset, "stop_verified", stop)
    return paint_installation, active, stopped


@pytest.mark.parametrize("change", ["old", "other_user", "wrong_path", "old_helper"])
def test_paint_preflight_never_closes_existing_or_unverified_processes(paint_processes, change):
    installation, active, stopped = paint_processes
    image = installation.executable
    if change == "wrong_path":
        image = installation.manifest.parent / "untrusted" / "mspaint.exe"
    elif change == "old_helper":
        image = Path(r"C:\waa_python\python.exe")
    active.append(fake_process(1, image, created=99 if change in {"old", "old_helper"} else 101, user="OtherUser" if change == "other_user" else "WDAGUtilityAccount"))
    with pytest.raises(reset.ResetFailure, match="paint"):
        reset.GuestProcesses("microsoft_paint")
    assert stopped == []


def test_paint_cleanup_only_stops_fresh_verified_target_and_helper(paint_processes):
    installation, active, stopped = paint_processes
    tracker = reset.GuestProcesses("microsoft_paint")
    active.extend([fake_process(1, installation.executable), fake_process(2, r"C:\waa_python\python.exe"), fake_process(900, installation.executable), fake_process(899, installation.executable)])
    tracker.close()
    assert set(stopped) == {1, 2}
    assert {item.pid for item in active} == {900, 899}


def test_other_paint_cases_block_before_original_task_or_name_based_kill(tmp_path, monkeypatch):
    path = tmp_path / "other.json"
    path.write_text(json.dumps({"id": "other-paint-case"}))
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    forbidden = mock.Mock(side_effect=AssertionError("No preparation, model or original postconfig before Paint case authorization"))
    monkeypatch.setattr(guest, "check_guest_readiness", forbidden)
    result = guest.run_case({"domain": "microsoft_paint", "case_relative": path.name, "case_sha256": sha256(path)}, retained=True)
    assert result["status"] == "blocked_guest"
    assert result["errors"][0]["reason"] == "paint_requires_supported_retained_case"
    forbidden.assert_not_called()
