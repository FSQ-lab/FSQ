# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from test_adapter import WAA
from test_calc_retained import fake_process

import guest_runner as guest
import image_rules
import native_rules
import process_rules
import session_reset as reset
from waa_eval import sha256


def cleanup_command(destination=r"C:\Users\Docker\Downloads\renamed-image.png", target="mspaint.exe", delay=2):
    return [
        "python",
        "-c",
        f"import pyautogui,time,subprocess; pyautogui.hotkey('ctrl','s'); time.sleep({delay}); "
        f"pyautogui.typewrite({destination!r}); pyautogui.press('enter'); subprocess.call('taskkill /im {target} /f')",
    ]


def capability_case(case_id="arbitrary-paint-case", command=None):
    return {
        "id": case_id,
        "instruction": "Test Paint operation",
        "related_apps": ["microsoft_paint"],
        "config": [],
        "evaluator": {
            "postconfig": [] if command is None else [{"type": "execute", "parameters": {"command": command}}],
            "func": "exact_match",
            "result": {"type": "rule", "rules": {"expected": True}},
            "expected": {"type": "rule", "rules": {"expected": True}},
        },
    }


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


@pytest.mark.parametrize(
    "retained,case_id,accepted",
    [(True, "new-save-case", True), (True, "renamed-resize-case", True), (False, "new-save-case", False), (True, "any-safe-paint-case", True)],
)
def test_paint_identity_validation_does_not_use_case_uuid_allowlist(tmp_path, monkeypatch, retained, case_id, accepted):
    path = tmp_path / "examples" / "microsoft_paint" / (case_id + ".json")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": case_id, "related_apps": ["microsoft_paint"]}))
    monkeypatch.setattr(guest, "CASES", tmp_path)
    entry = {"case_id": case_id, "case_relative": str(path.relative_to(tmp_path)), "case_sha256": sha256(path)}
    if accepted:
        assert guest.validate_case_entry(entry, "microsoft_paint", retained=True)["id"] == case_id
    else:
        with pytest.raises(reset.ResetFailure, match="paint_requires_retained_case"):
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


def test_targeted_cleanup_does_not_close_other_task_helpers(paint_processes):
    installation, active, stopped = paint_processes
    tracker = reset.GuestProcesses("microsoft_paint")
    active.extend([fake_process(1, installation.executable), fake_process(2, r"C:\waa_python\python.exe")])
    tracker.close_application("mspaint.exe")
    assert stopped == [1] and [item.pid for item in active] == [2]
    with pytest.raises(reset.ResetFailure, match="target_unverified"):
        tracker.close_application("chrome.exe")
    assert stopped == [1]
    tracker.close()
    assert stopped == [1, 2]


def test_all_original_paint_cases_have_id_independent_capability_results():
    sources = WAA / "src" / "win-arena-container" / "client" / "evaluation_examples_windows" / "examples" / "microsoft_paint"
    cases = [json.loads(path.read_bytes()) for path in sources.glob("*.json")]
    assert len(cases) == 3
    for config in cases:
        coverage = native_rules.case_coverage(config)
        assert coverage["fully_supported"], coverage["gaps"]
        assert native_rules.case_coverage(dict(config, id="completely-new-id")) == coverage


@pytest.mark.parametrize("destination,delay", [(r"C:\Temp\another output.png", 0), (r"C:\Users\Docker\Downloads\new-name.png", 3.5)])
def test_cleanup_plan_uses_data_paths_and_delays_not_original_program_text(destination, delay):
    command = cleanup_command(destination, delay=delay)
    plan = process_rules.python_cleanup_plan(command)
    assert plan is not None and plan.image == "mspaint.exe"
    assert ast.dump(ast.parse(plan.command[2])) == ast.dump(ast.Module(body=ast.parse(command[2]).body[:-1], type_ignores=[]))
    config = capability_case("never-seen-before", command)
    assert native_rules.case_coverage(config)["process_cleanup_targets"] == ["mspaint.exe"]


@pytest.mark.parametrize("variable", ["capture", "renamed_screenshot"])
def test_screenshot_cleanup_plan_preserves_arbitrary_local_names(variable):
    source = (
        f"import pyautogui,subprocess; from PIL import Image; {variable}=pyautogui.screenshot(); "
        f"print(type({variable})); {variable}.save('C:\\\\Temp\\\\new-shot.png'); "
        "subprocess.call(['TASKKILL.EXE','/F','/IM','mspaint.exe'])"
    )
    plan = process_rules.python_cleanup_plan(["python", "-c", source])
    assert plan is not None
    assert ast.dump(ast.parse(plan.command[2])) == ast.dump(ast.Module(body=ast.parse(source).body[:-1], type_ignores=[]))


@pytest.mark.parametrize(
    "prefix",
    ["import os", "pyautogui.hotkey('win','r')", "pyautogui.press('win')", "time.sleep(dynamic_value)", "pyautogui.press(['enter'])", "eval('1')"],
)
def test_unknown_python_operations_are_blocked_before_subprocess(tmp_path, monkeypatch, prefix):
    command = ["python", "-c", f"import pyautogui,time,subprocess; {prefix}; subprocess.call('taskkill /f /im mspaint.exe')"]
    assert process_rules.python_cleanup_plan(command) is None
    coverage = native_rules.case_coverage(capability_case("new-id", command))
    assert not coverage["fully_supported"]
    run = mock.Mock(side_effect=AssertionError("Unsupported code must never execute"))
    monkeypatch.setattr(native_rules.subprocess, "run", run)
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    environment = native_rules.NativeEnvironment(tmp_path / "cache")
    with pytest.raises(native_rules.BlockedRule):
        environment.command(command)
    run.assert_not_called()


def test_supported_plan_cannot_close_a_different_application(tmp_path, monkeypatch):
    run = mock.Mock(side_effect=AssertionError("Wrong task target must block before keyboard input"))
    monkeypatch.setattr(native_rules.subprocess, "run", run)
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    owner = SimpleNamespace(app_images={str(tmp_path / "mspaint.exe")}, close_application=mock.Mock())
    with pytest.raises(native_rules.BlockedRule, match="process_cleanup_target_outside_task"):
        native_rules.NativeEnvironment(tmp_path / "cache", task_processes=owner).command(cleanup_command(target="chrome.exe"))
    run.assert_not_called()
    owner.close_application.assert_not_called()


@pytest.mark.parametrize("filename", ["taskkill.png", "Stop-Process -Name.png"])
def test_safe_file_text_is_not_mistaken_for_a_process_kill_command(tmp_path, monkeypatch, filename):
    command = ["python", "-c", f"import pyautogui; pyautogui.typewrite({str(tmp_path / filename)!r})"]
    assert native_rules.case_coverage(capability_case("new-id", command))["fully_supported"]
    run = mock.Mock(return_value=native_rules.subprocess.CompletedProcess(command, 0, stdout="", stderr=""))
    monkeypatch.setattr(native_rules.subprocess, "run", run)
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    native_rules.NativeEnvironment(tmp_path / "cache").command(command)
    run.assert_called_once()


@pytest.mark.parametrize("unsupported", ["setup", "getter", "metric", "unsafe_process_command"])
def test_paint_admission_blocks_unsupported_behavior_not_case_id(tmp_path, monkeypatch, unsupported):
    path = tmp_path / "other.json"
    config = capability_case()
    if unsupported == "setup":
        config["config"] = [{"type": "not_implemented", "parameters": {}}]
    elif unsupported == "getter":
        config["evaluator"]["result"] = {"type": "not_implemented"}
    elif unsupported == "metric":
        config["evaluator"]["func"] = "not_implemented"
    else:
        config["evaluator"]["postconfig"] = [{"type": "execute", "parameters": {"command": "taskkill /f /im mspaint.exe"}}]
    path.write_text(json.dumps(config))
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    forbidden = mock.Mock(side_effect=AssertionError("No preparation, model or original postconfig before Paint case authorization"))
    monkeypatch.setattr(guest, "check_guest_readiness", forbidden)
    result = guest.run_case({"domain": "microsoft_paint", "case_relative": path.name, "case_sha256": sha256(path)}, retained=True)
    assert result["status"] == "blocked_rule"
    assert not result["coverage"]["fully_supported"]
    forbidden.assert_not_called()


def test_new_supported_case_id_reaches_environment_preflight(tmp_path, monkeypatch):
    source = tmp_path / "new.json"
    source.write_text(json.dumps(capability_case("never-known-to-runner")))
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    preflight = mock.Mock(side_effect=RuntimeError("test stops before GUI work"))
    monkeypatch.setattr(guest, "check_guest_readiness", preflight)
    result = guest.run_case({"domain": "microsoft_paint", "case_relative": source.name, "case_sha256": sha256(source)}, retained=True)
    preflight.assert_called_once()
    assert result["coverage"]["fully_supported"]
    assert result["errors"][0]["stage"] == "guest_readiness"


@pytest.mark.parametrize("command", [["python", "-c", "import os; os.system('task'+'kill /f /im mspaint.exe')"], ["cmd", "/c", "anything"], ["python", "-c", "eval('1')"]])
def test_paint_unknown_scripts_do_not_bypass_preflight_without_literal_kill(command):
    coverage = native_rules.case_coverage(capability_case("arbitrary", command))
    assert not coverage["fully_supported"]
    assert any(gap["reason"] == "python_operations_not_supported" for gap in coverage["gaps"])


def test_resize_postconfig_matches_original_and_never_executes_name_kill(tmp_path, monkeypatch):
    sources = WAA / "src" / "win-arena-container" / "client" / "evaluation_examples_windows" / "examples" / "microsoft_paint"
    source = next(path for path in sources.glob("*.json") if json.loads(path.read_bytes())["evaluator"]["result"]["type"] == "image_dimension_matches_input")
    case = json.loads(source.read_bytes())
    command = next(step["parameters"]["command"] for step in case["evaluator"]["postconfig"] if step["type"] == "execute")
    plan = process_rules.python_cleanup_plan(command)
    assert plan is not None and plan.image == "mspaint.exe"
    original_hash = sha256(source)
    calls = []

    def run(actual, **kwargs):
        assert actual[:2] == ["python", "-c"]
        assert "taskkill" not in actual[2]
        assert ast.dump(ast.parse(actual[2])) == ast.dump(ast.Module(body=ast.parse(command[2]).body[:-1], type_ignores=[]))
        calls.append("save")
        return native_rules.subprocess.CompletedProcess(actual, 0, stdout="", stderr="")

    monkeypatch.setattr(native_rules.subprocess, "run", run)
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    owner = SimpleNamespace(
        app_images={str(tmp_path / "mspaint.exe")}, close_application=lambda image: calls.append("verified_cleanup") or [{"pid": 7, "created": 101, "image": "verified mspaint.exe"}]
    )
    environment = native_rules.NativeEnvironment(tmp_path / "cache", task_processes=owner)
    assert environment.command(command).returncode == 0
    assert calls == ["save", "verified_cleanup"]
    assert environment.execution_adaptations[0]["policy"] == "validated_python_operations_then_verified_pid_cleanup/v1"
    assert sha256(source) == original_hash


@pytest.mark.parametrize("change", ["no_owner", "shell", "altered_program", "bare_kill"])
def test_paint_cleanup_adapter_never_guesses_or_executes_unsupported_kills(tmp_path, monkeypatch, change):
    run = mock.Mock(side_effect=AssertionError("No subprocess for unsupported Paint termination"))
    monkeypatch.setattr(native_rules.subprocess, "run", run)
    monkeypatch.setattr(native_rules, "require_guest", lambda: None)
    owner = None if change == "no_owner" else SimpleNamespace(app_images={str(tmp_path / "mspaint.exe")}, close_application=mock.Mock())
    environment = native_rules.NativeEnvironment(tmp_path / "cache", task_processes=owner)
    command = cleanup_command()
    if change == "altered_program":
        command[2] += "print('not an authorized postconfig')"
    elif change == "bare_kill":
        command = "taskkill /f /im mspaint.exe"
    with pytest.raises(native_rules.BlockedRule):
        environment.command(command, shell=change == "shell")
    run.assert_not_called()


def test_resize_case_requires_the_original_task_process_owner_before_preparation(tmp_path, monkeypatch):
    source = tmp_path / "resize.json"
    source.write_text(json.dumps(capability_case("new-case-with-required-cleanup", cleanup_command())))
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "CASES", tmp_path)
    forbidden = mock.Mock(side_effect=AssertionError("No model or environment without bound cleanup authority"))
    monkeypatch.setattr(guest, "check_guest_readiness", forbidden)
    result = guest.run_case({"domain": "microsoft_paint", "case_relative": source.name, "case_sha256": sha256(source)}, retained=True)
    assert result["errors"][0]["reason"] == "task_process_cleanup_owner_required"
    forbidden.assert_not_called()


def test_retained_resize_passes_exact_process_owner_to_case(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    owner = SimpleNamespace(close=lambda: [])
    received = []
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "EXCHANGE", exchange)
    monkeypatch.setattr(guest, "SCRATCH", home)
    monkeypatch.setattr(guest, "configure_runtime", lambda spec: None)
    monkeypatch.setattr(guest, "validate_case_entry", lambda *args, **kwargs: capability_case("new-case", cleanup_command()))

    def case_runner(spec, *, retained, processes):
        received.append(processes)
        assert retained is True
        return {"status": "scored", "score": 1}

    result = guest.run_retained_case(
        {"domain": "microsoft_paint", "case_id": "new-case", "case_sha256": "fixture", "sandbox_id": "owned", "fsq_sources": {}},
        exchange,
        case_runner=case_runner,
        processes_factory=lambda domain: owner,
        application_probe=lambda domain: {"application": domain},
    )
    assert received == [owner]
    assert result["application_cleanup"] == "closed_verified_app_and_helpers"


@pytest.mark.parametrize("size,expected", [((800, 600), True), ((799, 600), False), ((800, 601), False), ((600, 800), False)])
def test_original_resize_getter_checks_exact_saved_pixels(tmp_path, size, expected):
    from PIL import Image

    path = tmp_path / "CanvasSize.png"
    Image.new("RGB", size).save(path)
    assert image_rules.get("image_dimension_matches_input", {"filepath": str(path), "width": "800", "height": "600"}) is expected
