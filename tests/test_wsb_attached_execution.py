# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from fsq_agent.adapters.cli import _windows_sandbox as runner
from fsq_agent.adapters.cli import main
from fsq_agent.application import ApplicationError, QuickTestSandboxSpec


def test_attached_runs_keep_separate_reports_and_do_not_share_ownership_file(monkeypatch, tmp_path):
    user_root = tmp_path / "user"
    quick_root = user_root / "quick-test"
    quick_root.mkdir(parents=True)
    state_file = quick_root / "wsb-sandbox.json"
    state_file.write_text("verified host lease", encoding="utf-8")
    staging = user_root / "wsb-staging-test"
    staging.mkdir()
    lease = SimpleNamespace(staging_dir=staging, wsb_id="active-id", mounts=())
    finished = []
    slot = SimpleNamespace(acquire=lambda **_: lease, finish=lambda _, **kwargs: finished.append(kwargs))
    shares = []
    directories = []
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(runner, "_resolve_wsb_executable", lambda: Path("wsb.exe"))
    monkeypatch.setattr(runner, "slot_lock", contextlib.nullcontext)
    monkeypatch.setattr(runner, "_wsb_slot", lambda *args: slot)
    monkeypatch.setattr(runner, "_discover_python_mounts", lambda: (tmp_path, (), None))
    monkeypatch.setattr(runner, "_share_wsb_folder", lambda _, __, host, guest, *, writable: shares.append((host, guest, writable)))
    monkeypatch.setattr(runner, "_stage_sandbox_runtime", lambda *args: None)
    monkeypatch.setattr(runner, "_connect_and_background_sandbox_window", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "_wait_for_existing_login_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "_run_wsb_command", lambda *args, **kwargs: None)
    runner._prepare_warm_sandbox(Path("wsb.exe"), QuickTestSandboxSpec(), lease)

    def no_disposable(*args, **kwargs):
        pytest.fail("warm execution must not start or stop a disposable sandbox")

    monkeypatch.setattr(runner, "_start_sandbox_instance", no_disposable)
    monkeypatch.setattr(runner, "_stop_sandbox_instance", no_disposable)

    class Guest:
        def __init__(self, args, **kwargs):
            directories.append(args[args.index("-c") + 1])
            self.args = args

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(runner, "subprocess", SimpleNamespace(Popen=Guest, DEVNULL=runner.subprocess.DEVNULL, TimeoutExpired=runner.subprocess.TimeoutExpired))

    case = tmp_path / "smoke.fsq.yaml"
    case.write_text("schemaVersion: fsq.ai-test/v1\nname: Fixture\nplatform: windows\n---\n- waitMs:\n    duration_ms: 10\n", encoding="utf-8")

    def collect(*, staging_dir, guest_mount_root, host_mount_root, **_):
        command = json.loads((staging_dir / "command.json").read_text(encoding="utf-8"))
        assert command["sandbox_reused"] is True
        strict = "test" in command["cli_args"]
        if strict:
            assert (staging_dir / "case_src/000/smoke.fsq.yaml").read_bytes() == case.read_bytes()
        mirrored_root = staging / "artifacts"
        assert not any(mirrored_root.iterdir())
        run_id = f"iteration-{len(directories)}"
        run = mirrored_root / ".fsq" / "runs" / "windows" / run_id
        run.mkdir(parents=True)
        (run / "report.html").write_text(run_id, encoding="utf-8")
        (staging_dir / "done.marker").touch()
        (staging_dir / "cleanup.marker").touch()
        (staging_dir / "exit_code.txt").write_text("0", encoding="ascii")
        completed = {"run_id": run_id, "report_path": str(host_mount_root / run.relative_to(mirrored_root) / "report.html")}
        return 0, {"type": "result", "result": {"cases": [completed]} if strict else completed}, ""

    monkeypatch.setattr(runner, "_stream_and_collect_guest_result", collect)
    outcomes = [
        runner.execute_in_windows_sandbox(runner.SandboxCommandSpec(kind, tmp_path, "jsonl", True, goal="verify", case_path=case, user_config_root=user_root, cli_wsb=True))
        for kind in ("quick_test_run", "case_create", "case_test")
    ]

    assert len(set(directories)) == 3
    for index, outcome in enumerate(outcomes, 1):
        run_id = f"iteration-{index}"
        payload = outcome.terminal_record["result"]
        completed = payload["cases"][0] if "cases" in payload else payload
        assert completed["run_id"] == run_id
        assert Path(completed["report_path"]).read_text(encoding="utf-8") == run_id
    assert finished == [{"last_run_id": f"iteration-{index}", "healthy": True} for index in range(1, 4)]
    assert state_file.read_text(encoding="utf-8") == "verified host lease"
    assert any(host == staging / "artifacts" and writable for host, _, writable in shares)
    assert all(not state_file.is_relative_to(host) for host, _guest, writable in shares if writable)


def test_cli_wsb_opt_in_excludes_other_callers(monkeypatch, tmp_path):
    specs = []

    def execute(spec, **_):
        specs.append(spec)
        return runner.SandboxExecutionOutcome(0, {"type": "result", "result": {"status": "success"}}, "")

    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", execute)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fsq.yaml").write_text("windows:\n  app: notepad\n  sandbox: wsb\n", encoding="utf-8")
    case = tmp_path / "fixture.fsq.yaml"
    case.touch()
    monkeypatch.setattr("fsq_agent.adapters.cli._main.discover_quick_test_suite_cases", lambda **_: ("windows", [SimpleNamespace(case_path=case)]))
    result = CliRunner().invoke(main, ["--output", "json", "case", "test", str(case), "--platform", "windows"])
    assert result.exit_code == 0, result.output
    assert specs[0].cli_wsb is True
    assert specs[0].app == "notepad"
    assert specs[0].app_source == "project_config"
    assert not runner.SandboxCommandSpec("quick_test_run", Path.cwd(), "human", False).cli_wsb


def test_sandbox_ci_destination_cannot_replace_the_source_case(monkeypatch, tmp_path):
    case = tmp_path / "smoke.fsq.yaml"
    original = b"schemaVersion: fsq.ai-test/v1\nname: Fixture\nplatform: windows\n---\n- waitMs:\n    duration_ms: 10\n"
    case.write_bytes(original)
    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", lambda *a, **k: pytest.fail("must reject unsafe export before Windows Sandbox"))
    result = CliRunner().invoke(main, ["--output", "json", "case", "test", str(case), "--sandbox", "wsb", "--markdown-summary", str(case)])
    assert result.exit_code == 2, result.output
    assert json.loads(result.output)["operation"] == "case.test"
    assert case.read_bytes() == original


def test_cancelled_batch_does_not_start_a_vm_after_waiting_for_the_slot(monkeypatch, tmp_path):
    cancelled = False

    @contextlib.contextmanager
    def wait_for_slot():
        nonlocal cancelled
        cancelled = True
        yield

    monkeypatch.setattr(runner, "slot_lock", wait_for_slot)
    monkeypatch.setattr(runner, "_require_wsb_executable", lambda: Path("wsb.exe"))
    monkeypatch.setattr(runner, "resolve_run_store_root", lambda *_: pytest.fail("a cancelled batch cannot prepare a guest"))
    spec = runner.SandboxCommandSpec("quick_test_replay", tmp_path, "json", True, user_config_root=tmp_path)
    outcome = runner.execute_in_windows_sandbox(spec, cancel_check=lambda: cancelled)
    assert outcome.exit_code == 130
    assert outcome.terminal_record is None


def test_doctor_preserves_readiness_if_sandbox_housekeeping_fails(monkeypatch, tmp_path):
    root = tmp_path / ".fsq" / "quick-test"
    root.mkdir(parents=True)
    (root / "wsb-sandbox.json").touch()
    monkeypatch.setattr(runner.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(runner.sys, "platform", "win32")

    def unavailable():
        raise runner._sandbox_unavailable("WSB CLI not found", "Restore Windows Sandbox.")

    monkeypatch.setattr(runner, "_require_wsb_executable", unavailable)
    monkeypatch.setattr(runner, "slot_lock", contextlib.nullcontext)
    monkeypatch.setattr("fsq_agent.environments.providers._windows._locate_wsb_executable", lambda: None)
    with CliRunner().isolated_filesystem(temp_dir=tmp_path):
        result = CliRunner().invoke(main, ["--output", "json", "doctor", "--platform", "windows", "--sandbox", "wsb"])
    message = json.loads(result.output)
    assert message["type"] == "result"
    assert any("managed Sandbox state could not be reconciled" in warning for warning in message["result"]["warnings"])
    assert any(platform["platform"] == "windows" for platform in message["result"]["platforms"])


@pytest.mark.parametrize("journal_kind", ["quick-test", "project", "wrong-host", "wrong-run"])
def test_stop_recovers_only_verified_legacy_quick_test_history(monkeypatch, tmp_path, journal_kind):
    user_root = tmp_path / "user"
    quick_root = user_root / "quick-test"
    quick_root.mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    sandbox_id = "00000000-0000-0000-0000-000000000001"
    staging = user_root / f"wsb-staging-{sandbox_id}"
    mirror_name = "case-workspace" if journal_kind == "project" else "quick-workspace"
    mirror = staging / mirror_name
    run = mirror / ".fsq/runs/windows/run-id"
    suite = mirror / ".fsq/suites/suite-id"
    run.mkdir(parents=True)
    suite.mkdir(parents=True)
    run_record = {"run_id": "different" if journal_kind == "wrong-run" else "run-id", "platform": "windows"}
    (run / "run.json").write_text(json.dumps(run_record), encoding="utf-8")
    (run / "report.md").write_bytes(b"recoverable Run evidence")
    suite_bytes = b'{"suite_id": "suite-id", "platform": "windows"}'
    (suite / "suite-result.json").write_bytes(suite_bytes)
    (mirror / "guest-only.fsq.yaml").touch()
    journal = staging / ".workspace-publication.json"
    journal.write_text(json.dumps({"mirror": mirror_name, "host": str(project if journal_kind in {"wrong-host", "project"} else quick_root)}), encoding="utf-8")
    monkeypatch.setattr(runner, "_run_wsb_command", lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout='{"WindowsSandboxEnvironments": []}'))
    slot = runner._wsb_slot(user_root, Path("wsb.exe"))
    lease = runner.Lease(sandbox_id, staging, (), "0" * 64, 0, None, None, "attached", None)
    slot._write(lease)

    if journal_kind.startswith("wrong-"):
        with pytest.raises(ApplicationError, match="Failed to recover"):
            slot.stop()
        assert journal.is_file()
        assert not (quick_root / ".fsq/runs/windows/run-id").exists()
    else:
        assert slot.stop()["state"] == "stopped"
        assert not staging.exists()
        if journal_kind == "quick-test":
            assert (quick_root / run.relative_to(mirror) / "report.md").read_bytes() == b"recoverable Run evidence"
            assert (quick_root / suite.relative_to(mirror) / "suite-result.json").read_bytes() == suite_bytes
            assert not (quick_root / "guest-only.fsq.yaml").exists()
        else:
            assert not (quick_root / ".fsq/runs").exists()
    assert not list(project.iterdir())
    assert not (user_root / "config.yaml").exists()


@pytest.mark.parametrize(
    ("kind", "cli_wsb", "stop_succeeds", "recorded", "export_failure"),
    [
        ("quick_test_replay", False, True, False, None),
        ("quick_test_replay", True, True, False, "missing_junit"),
        ("quick_test_replay", True, False, False, None),
        ("quick_test_replay", True, True, True, None),
        ("case_test", True, True, False, None),
        ("case_test", True, True, False, "replace_junit"),
    ],
)
def test_disposable_replay_keeps_lease_private_and_publishes_only_after_stop(monkeypatch, tmp_path, kind, cli_wsb, stop_succeeds, recorded, export_failure):
    user_root = tmp_path / "user"
    quick_root = user_root / "quick-test"
    quick_root.mkdir(parents=True)
    lease_file = quick_root / "wsb-sandbox.json"
    if kind == "quick_test_replay":
        lease_file.write_text("invalid lease must not become guest-writable", encoding="utf-8")
    source_dir = quick_root / ".fsq/runs/windows/existing-run" if recorded else quick_root
    source_dir.mkdir(parents=True, exist_ok=True)
    case = source_dir / ("recorded.fsq.yaml" if recorded else "smoke.fsq.yaml")
    source = "schemaVersion: fsq.ai-test/v1\nname: Smoke\nplatform: windows\n"
    case.write_text(source + "onCaseStart: {runCase: child.fsq.yaml}\n---\n- launchApp\n", encoding="utf-8")
    (source_dir / "child.fsq.yaml").write_text(source + "---\n- uiSnapshot\n", encoding="utf-8")
    if recorded:
        (source_dir / "recording.json").write_text("private Run metadata", encoding="utf-8")
    staging_root = tmp_path / "disposable-staging"
    junit = tmp_path / "ci" / "junit.xml"
    markdown = tmp_path / "ci" / "summary.md"
    report_suffix = ".fsq/runs/windows/run-id/report.md"
    status = "failed" if export_failure else "success"
    if export_failure == "replace_junit":
        junit.mkdir(parents=True)
    staging_root.mkdir()
    monkeypatch.setattr(runner, "tempfile", SimpleNamespace(mkdtemp=lambda **_: str(staging_root), NamedTemporaryFile=runner.tempfile.NamedTemporaryFile))
    running = False
    sandbox_id = "00000000-0000-0000-0000-000000000001"

    def start(*args, **kwargs):
        nonlocal running
        running = True
        return sandbox_id

    shares = {}
    monkeypatch.setattr(runner, "_require_wsb_executable", lambda: Path("wsb.exe"))
    monkeypatch.setattr(runner, "slot_lock", contextlib.nullcontext)
    monkeypatch.setattr(runner, "_discover_python_mounts", lambda: (tmp_path, (), None))
    monkeypatch.setattr(runner, "_stage_sandbox_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "_start_sandbox_instance", start)
    monkeypatch.setattr(runner, "_connect_and_background_sandbox_window", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "_wait_for_existing_login_session", lambda *args, **kwargs: None)

    def command(_executable, args, **_):
        nonlocal running
        if args[0] == "stop" and stop_succeeds:
            running = False
        environments = [{"Id": sandbox_id}] if running else []
        return SimpleNamespace(returncode=0, stdout=json.dumps({"WindowsSandboxEnvironments": environments}) if args[0] == "list" else "")

    def collect(*, staging_dir, guest_mount_root, host_mount_root, **_):
        inputs = staging_dir / "case_src/000"
        assert (inputs / case.name).is_file()
        assert (inputs / "child.fsq.yaml").is_file()
        if recorded:
            assert not (inputs / "recording.json").exists()
            assert not (shares[guest_mount_root] / ".fsq/runs/windows/existing-run").exists()
        assert not any(lease_file.is_relative_to(host) for host in shares.values())
        suite = shares[guest_mount_root] / ".fsq" / "suites" / "one"
        suite.mkdir(parents=True)
        guest_report = guest_mount_root.replace("\\", "/") + "/" + report_suffix
        suite_result = {
            "suite_id": "one",
            "status": status,
            "suite_result_path": str(host_mount_root / suite.relative_to(shares[guest_mount_root]) / "suite-result.json"),
            "junit_xml_path": r"C:\fsq_sandbox\_suite_junit.xml",
            "markdown_summary_path": r"C:\fsq_sandbox\_suite_summary.md",
            "cases": [{"run_id": "run-id", "status": status, "report_path": guest_report}],
            "warnings": ["original guest warning"],
        }
        (suite / "suite-result.json").write_text(json.dumps(suite_result), encoding="utf-8")
        if export_failure != "missing_junit":
            (staging_dir / "_suite_junit.xml").write_text(f'<testcase report="{guest_report}"/>', encoding="utf-8")
        (staging_dir / "_suite_summary.md").write_text(f"Report: {guest_report}", encoding="utf-8")
        assert not junit.is_file()
        assert not markdown.exists()
        return int(status == "failed"), {"type": "result", "status": status, "result": suite_result}, ""

    monkeypatch.setattr(runner, "_run_wsb_command", command)
    monkeypatch.setattr(runner, "_share_wsb_folder", lambda _, __, host, guest, *, writable: shares.update({guest: host}) if writable else None)
    monkeypatch.setattr(runner, "_stream_and_collect_guest_result", collect)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(poll=lambda: 0, wait=lambda timeout: 0))
    spec = runner.SandboxCommandSpec(kind, tmp_path, "json", True, case_path=case, user_config_root=user_root, cli_wsb=cli_wsb, junit_xml_path=junit, markdown_summary_path=markdown)
    if stop_succeeds:
        outcome = runner.execute_in_windows_sandbox(spec)
        assert outcome.exit_code == int(status == "failed")
        assert outcome.terminal_record["status"] == status
        payload = outcome.terminal_record["result"]
        suite = json.loads(Path(payload["suite_result_path"]).read_text(encoding="utf-8"))
        report_ref = (quick_root / report_suffix).as_posix()
        assert suite["cases"][0]["report_path"] == report_ref
        assert payload["status"] == suite["status"] == status
        assert payload["cases"][0]["status"] == suite["cases"][0]["status"] == status
        assert payload["cases"][0]["run_id"] == "run-id"
        assert suite["warnings"] == payload["warnings"]
        if export_failure:
            assert payload["junit_xml_path"] is None
            assert suite["junit_xml_path"] is None
            assert payload["warnings"][0] == "original guest warning"
            assert payload["warnings"][-1].startswith("quick_test.junit_export_failed:")
            assert not junit.is_file()
        else:
            assert Path(payload["junit_xml_path"]) == junit
            assert report_ref in junit.read_text(encoding="utf-8")
        assert Path(payload["markdown_summary_path"]) == markdown
        assert report_ref in markdown.read_text(encoding="utf-8")
        assert suite["markdown_summary_path"] == str(markdown)
        assert not staging_root.exists()
    else:
        with pytest.raises(ApplicationError, match="still running"):
            runner.execute_in_windows_sandbox(spec)
        assert not (quick_root / ".fsq" / "suites").exists()
        assert (staging_root / "artifacts/.fsq/suites/one/suite-result.json").is_file()
        assert not (staging_root / "user_cfg").exists()
        assert not junit.exists()
        assert not markdown.exists()
    if kind == "quick_test_replay":
        assert lease_file.read_text(encoding="utf-8") == "invalid lease must not become guest-writable"
