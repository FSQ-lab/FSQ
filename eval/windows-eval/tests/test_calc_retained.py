# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""No live process, GUI, or model dependencies are permitted in these tests."""

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import guest_runner as guest
import launch_context
import session_reset as reset
from goal_context import build_goal_context
from native_rules import BlockedRule
from waa_eval import DEFAULT_CASES_ROOT, resolve_case_paths, sha256
from wsb_driver import fsq_command

STOP_VERIFIED = reset.stop_verified
DOCUMENT = r"C:\Users\Docker\Downloads\Customers_New_7digit_Id.xlsx"
CASE = resolve_case_paths(DEFAULT_CASES_ROOT)[0] / "examples/libreoffice_calc/0bf05a7d-b28b-44d2-955a-50b41e24012a-WOS.json"


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Live process/GUI access forbidden")

    # Replace dangerous dependencies BEFORE disabling either guest guard.
    monkeypatch.setattr(guest.subprocess, "Popen", forbidden)
    monkeypatch.setattr(guest.subprocess, "run", forbidden)
    monkeypatch.setattr(guest.os, "startfile", forbidden)
    monkeypatch.setattr(reset, "stop_verified", forbidden)
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=forbidden, process_iter=forbidden))
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(reset, "require_guest", lambda: None)


def test_original_document_context_preserves_source_and_instruction():
    config = json.loads(CASE.read_bytes())
    before = copy.deepcopy(config)
    context = launch_context.calc_launch_context(config, case_sha256=sha256(CASE))
    assert context["fsq_launch_args"] == [DOCUMENT]
    assert context["source_setup_index"] == 1
    goal = build_goal_context(config, case_sha256=sha256(CASE), workbook_path=context["document_path"])
    assert goal["original_instruction"] == config["instruction"]
    assert DOCUMENT in goal["submitted_goal"]
    assert "original format" in goal["submitted_goal"]
    assert "gold" not in goal["submitted_goal"].lower()
    assert fsq_command("python", goal["submitted_goal"], launch_args=context["fsq_launch_args"])[-1] == "--launch-arg=" + DOCUMENT
    assert config == before


@pytest.mark.parametrize("change", ["missing", "multiple", "relative", "non_xlsx", "outside", "traversal", "no_download", "late_download", "nul"])
def test_invalid_document_handoff_blocks(change):
    config = json.loads(CASE.read_bytes())
    steps = config["config"]
    if change == "missing":
        steps.pop()
    elif change == "multiple":
        steps.append(copy.deepcopy(steps[-1]))
    elif change == "no_download":
        steps.pop(0)
    elif change == "late_download":
        steps.reverse()
    else:
        path = {
            "relative": "book.xlsx",
            "non_xlsx": DOCUMENT.replace(".xlsx", ".csv"),
            "outside": r"C:\Windows\book.xlsx",
            "traversal": r"C:\Users\Docker\Downloads\..\book.xlsx",
            "nul": DOCUMENT + "\0",
        }[change]
        steps[0]["parameters"]["files"][0]["path"] = path
        steps[1]["parameters"]["path"] = path
    with pytest.raises(BlockedRule, match="calc_"):
        launch_context.calc_launch_context(config, case_sha256="fixture")


@pytest.mark.parametrize(
    "domain,apps,retained,accepted",
    [
        ("libreoffice_calc", ["libreoffice-calc"], True, True),
        ("libreoffice_calc", ["libreoffice_calc"], True, True),
        ("libreoffice_calc", ["libreoffice calc"], True, True),
        ("libreoffice_calc", ["libreoffice-calc"], False, False),
        ("libreoffice_calc", ["libreoffice calc"], False, False),
        ("libreoffice_calc", ["libreoffice-writer"], True, False),
        ("chrome", ["libreoffice-calc"], True, False),
        ("chrome", ["libreoffice calc"], True, False),
    ],
)
def test_alias_acceptance_is_retained_and_calc_only(tmp_path, monkeypatch, domain, apps, retained, accepted):
    path = tmp_path / "examples" / domain / "one.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": "one", "related_apps": apps}))
    monkeypatch.setattr(guest, "CASES", tmp_path)
    entry = {"case_id": "one", "case_relative": str(path.relative_to(tmp_path)), "case_sha256": sha256(path)}
    if accepted:
        assert guest.validate_case_entry(entry, domain, retained=retained)["related_apps"] == apps
    else:
        with pytest.raises(reset.ResetFailure):
            guest.validate_case_entry(entry, domain, retained=retained)
    with pytest.raises(reset.ResetFailure, match="unsupported_domain"):
        reset.reset_contract("libreoffice_calc")


def installed(tmp_path, monkeypatch):
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    directory = tmp_path / "LibreOffice" / "program"
    directory.mkdir(parents=True)
    for name in ("scalc.exe", "soffice.exe", "soffice.bin"):
        (directory / name).write_bytes(name.encode())
    return directory


def test_verified_installation_diagnostics_and_path(tmp_path, monkeypatch):
    directory = installed(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetFileVersionInfo=lambda *args: {"FileVersionMS": (26 << 16) | 8, "FileVersionLS": (3 << 16) | 1}))
    diagnostic = guest.retained_application("libreoffice_calc")
    assert diagnostic["version"] == "26.8.3.1"
    assert {Path(item["executable"]).name for item in diagnostic["program_files"]} == {"scalc.exe", "soffice.exe", "soffice.bin"}
    assert all(item["exe_sha256"] == sha256(Path(item["executable"])) for item in diagnostic["program_files"])
    assert str(directory) in guest.existing_application_directories(tmp_path)
    (directory / "soffice.exe").unlink()
    with pytest.raises(reset.ResetFailure, match="calc_program"):
        guest.retained_application("libreoffice_calc")
    assert str(directory) not in guest.existing_application_directories(tmp_path)


def fake_process(pid, image, *, created=101, user="WDAGUtilityAccount", parents=()):
    return SimpleNamespace(pid=pid, exe=lambda: str(image), name=lambda: Path(image).name, create_time=lambda: created, username=lambda: user, parents=lambda: parents)


def tracker(tmp_path, monkeypatch, initial=()):
    directory = installed(tmp_path, monkeypatch)
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "x86"))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(reset.time, "time", lambda: 100)
    controller = fake_process(900, "controller.exe", parents=(fake_process(899, "parent.exe"),))
    active = list(initial)
    stopped = []
    api = SimpleNamespace(Process=lambda pid=None: controller, process_iter=lambda: list(active), NoSuchProcess=LookupError)
    monkeypatch.setitem(sys.modules, "psutil", api)
    monkeypatch.setattr(reset, "stop_verified", lambda record, factory: (stopped.append(record), active.remove(next(p for p in active if p.pid == record["pid"]))))
    return directory, active, stopped


@pytest.mark.parametrize(
    "name,user,created,wrong_path",
    [
        ("soffice.bin", "WDAGUtilityAccount", 99, False),
        ("scalc.exe", "OtherUser", 101, False),
        ("soffice.exe", "WDAGUtilityAccount", 101, True),
        ("swriter.exe", "WDAGUtilityAccount", 101, False),
    ],
)
def test_preexisting_office_blocks_without_stopping_anything(tmp_path, monkeypatch, name, user, created, wrong_path):
    directory, active, stopped = tracker(tmp_path, monkeypatch)
    active.append(fake_process(1, (tmp_path if wrong_path else directory) / name, created=created, user=user))
    with pytest.raises(reset.ResetFailure, match="office"):
        reset.GuestProcesses("libreoffice_calc")
    assert stopped == []


def test_fresh_calc_helpers_close_but_old_or_unverified_process_blocks_all_cleanup(tmp_path, monkeypatch):
    directory, active, stopped = tracker(tmp_path, monkeypatch)
    processes = reset.GuestProcesses("libreoffice_calc")
    active.extend(fake_process(i, directory / name) for i, name in enumerate(("scalc.exe", "soffice.exe", "soffice.bin"), 1))
    active.append(fake_process(7, directory / "soffice.bin", created=99))
    with pytest.raises(reset.ResetFailure, match="office"):
        processes.close()
    assert stopped == []
    active.pop()
    assert len(processes.close()) == 3
    assert len(stopped) == 3


def test_calc_controller_and_ancestors_are_never_stopped(tmp_path, monkeypatch):
    directory, active, stopped = tracker(tmp_path, monkeypatch)
    processes = reset.GuestProcesses("libreoffice_calc")
    active.extend(fake_process(pid, directory / "soffice.bin") for pid in (900, 899))
    assert processes.close() == []
    assert stopped == []


@pytest.mark.parametrize("changed", ["created", "image", "user", "controller"])
def test_stop_revalidates_exact_calc_pid_before_termination(monkeypatch, changed):
    stopped = []
    image = r"C:\Program Files\LibreOffice\program\soffice.bin"
    process = fake_process(7, image, created=101)
    process.terminate = lambda: stopped.append(7)
    process.wait = lambda **kwargs: None
    if changed == "created":
        process.create_time = lambda: 102
    elif changed == "image":
        process.exe = lambda: r"C:\Other\soffice.bin"
    elif changed == "user":
        process.username = lambda: "OtherUser"
    else:
        monkeypatch.setattr(reset.os, "getpid", lambda: 7)
    with pytest.raises(reset.ResetFailure, match="PID_identity"):
        STOP_VERIFIED({"pid": 7, "created": 101, "image": image}, lambda _: process, guard=lambda: None)
    assert stopped == []


def test_calc_path_is_inherited_by_original_soffice_postconfig(tmp_path, monkeypatch):
    directory = installed(tmp_path, monkeypatch)
    monkeypatch.setattr(guest, "SCRATCH", tmp_path)
    monkeypatch.setattr(guest.site, "addsitedir", lambda _: None)
    monkeypatch.setattr(guest.os, "add_dll_directory", lambda _: None)
    monkeypatch.setitem(sys.modules, "comtypes", None)
    monkeypatch.setenv("PATH", "original-path")
    guest.configure_runtime({"guest_sites": []})
    assert str(directory) in guest.os.environ["PATH"].split(guest.os.pathsep)
    assert json.loads(CASE.read_bytes())["evaluator"]["postconfig"][-1]["parameters"]["command"][0] == "soffice"


@pytest.mark.parametrize("prepared_file", [True, False])
@pytest.mark.parametrize("cli_timeout", [False, True])
def test_actual_calc_case_wires_same_workbook_to_cli_and_preserves_evaluation(tmp_path, monkeypatch, prepared_file, cli_timeout):
    from case_progress import CaseProgress

    config = json.loads(CASE.read_bytes())
    source = tmp_path / "source.json"
    source.write_bytes(CASE.read_bytes())
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    events = []
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "SCRATCH", tmp_path)
    monkeypatch.setattr(guest, "EXCHANGE", tmp_path)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    monkeypatch.setattr(guest.Path, "home", lambda: home)
    monkeypatch.setattr(guest.Path, "samefile", lambda *args: True)
    monkeypatch.setattr(guest, "check_guest_readiness", lambda _: {})
    monkeypatch.setattr(guest, "stage_guest_configuration", lambda *args: None)
    monkeypatch.setattr(guest.time, "sleep", lambda _: None)
    progress = CaseProgress(tmp_path, {"case_id": config["id"], "domain": "libreoffice_calc"})
    progress.record("preparing", "running")
    monkeypatch.setattr(guest, "_CASE_PROGRESS", progress)

    class Environment:
        def __init__(self, *args, **kwargs):
            pass

        def setup(self, steps):
            assert progress.snapshot()["phase"] == "setup"
            assert progress.snapshot()["phase_status"] == "running"
            assert steps == [s for s in config["config"] if s.get("type") not in {"open", "sleep"}]
            if prepared_file:
                (downloads / Path(DOCUMENT).name).write_bytes(b"prepared workbook")
            events.append("setup")

        def close(self):
            events.append("environment_close")

    def launch(command, **kwargs):
        assert progress.snapshot()["phase"] == "fsq"
        assert progress.snapshot()["phase_status"] == "running"
        assert command[-1] == "--launch-arg=" + DOCUMENT
        assert "original format" in command[command.index("--goal") + 1]
        kwargs["stdout"].write("{}")
        events.append("cli")
        wait = mock.Mock(side_effect=guest.subprocess.TimeoutExpired("fixture", 10)) if cli_timeout else mock.Mock()
        return SimpleNamespace(returncode=0, wait=wait)

    def evaluate(evaluator, environment):
        assert progress.snapshot()["phase"] == "eval"
        assert progress.snapshot()["phase_status"] == "running"
        assert evaluator == config["evaluator"]
        events.append("original_evaluate")
        return {"status": "scored", "score": 1}

    monkeypatch.setattr(guest, "NativeEnvironment", Environment)
    monkeypatch.setattr(guest.subprocess, "Popen", launch)
    monkeypatch.setattr(guest, "project_cli", lambda _: {"run_id": "fixture"})
    monkeypatch.setattr(guest, "export_run_evidence", lambda *args: events.append("evidence") or {"status": "exported", "files": []})
    monkeypatch.setattr(guest, "evaluate", evaluate)
    result = guest.run_case(
        {"domain": "libreoffice_calc", "case_relative": source.name, "case_sha256": sha256(source), "has_assets": False, "allow_case_downloads": False, "fsq_timeout": 10},
        retained=True,
    )
    if not prepared_file:
        assert result["status"] == "blocked_guest"
        assert result["errors"][0]["reason"] == "calc_prepared_workbook_missing"
        assert events == ["setup", "environment_close"]
        assert progress.snapshot()["phase"] == "setup"
        assert progress.snapshot()["phase_status"] == "blocked"
        return
    if cli_timeout:
        assert result["status"] == "blocked_guest"
        assert result["score"] is None
        assert events == ["setup", "cli", "environment_close"]
        assert progress.snapshot()["phase"] == "fsq"
        assert progress.snapshot()["phase_status"] == "failed"
        assert progress.snapshot()["error_type"] == "TimeoutExpired"
        return
    assert result["status"] == "scored", result
    assert result["goal_context"]["original_instruction"] == config["instruction"]
    assert events == ["setup", "cli", "evidence", "original_evaluate", "environment_close"]
    assert source.read_bytes() == CASE.read_bytes()
    assert [(entry["phase"], entry["status"]) for entry in progress.snapshot()["history"]] == [
        ("preparing", "running"),
        ("preparing", "completed"),
        ("setup", "running"),
        ("setup", "completed"),
        ("fsq", "running"),
        ("fsq", "completed"),
        ("evidence_export", "running"),
        ("evidence_export", "completed"),
        ("eval", "running"),
        ("eval", "completed"),
    ]


def test_office_preflight_failure_blocks_retained_preparation_and_cleanup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    directory, active, stopped = tracker(tmp_path, monkeypatch)
    active.append(fake_process(1, directory / "soffice.bin", created=99))
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "SCRATCH", tmp_path)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "configure_runtime", lambda _: None)
    monkeypatch.setattr(guest, "validate_case_entry", lambda *args, **kwargs: {})

    def forbidden(*args):
        pytest.fail("No case preparation or probe after unsafe preflight")

    result = guest.run_retained_case(
        {"domain": "libreoffice_calc", "case_id": "one", "case_sha256": "fixture", "sandbox_id": "owned", "fsq_sources": {}},
        exchange,
        case_runner=forbidden,
        application_probe=forbidden,
    )
    assert result["status"] == "blocked_guest"
    assert result["errors"][0]["reason"] == "office_process_not_owned_fresh_verified"
    assert result["application_cleanup"] == "not_attempted"
    assert stopped == []


@pytest.mark.parametrize("flag", ["reset_between_cases", "verify_session_reuse"])
@pytest.mark.parametrize("domain", ["libreoffice_calc", "windows_calc"])
def test_retained_calc_never_captures_or_restores_reset_baseline(tmp_path, flag, domain):
    with pytest.raises(ValueError, match="does not capture or restore"):
        guest.run_retained_case({"domain": domain, flag: True}, tmp_path)


def test_calc_standalone_runner_blocks_before_preparation(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_bytes(CASE.read_bytes())
    monkeypatch.setattr(guest, "CASES", tmp_path)
    monkeypatch.setattr(guest, "check_guest_readiness", lambda _: pytest.fail("No standalone Calc preparation"))
    result = guest.run_case({"domain": "libreoffice_calc", "case_relative": source.name, "case_sha256": sha256(source)})
    assert result["status"] == "blocked_guest"
    assert result["errors"][0]["reason"] == "calc_requires_retained_case"
