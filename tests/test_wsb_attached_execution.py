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

    def collect(*, staging_dir, guest_mount_root, host_mount_root, **_):
        command = json.loads((staging_dir / "command.json").read_text(encoding="utf-8"))
        assert command["sandbox_reused"] is True
        mirrored_root = staging / "quick-workspace"
        run_id = f"iteration-{len(directories)}"
        run = mirrored_root / ".fsq" / "runs" / "windows" / run_id
        run.mkdir(parents=True)
        (run / "report.html").write_text(run_id, encoding="utf-8")
        config = mirrored_root / ".fsq" / "config" / "config.windows.yaml"
        if not config.exists():
            config.parent.mkdir()
            config.write_text(
                json.dumps({"version": 2, "name": "quick-test", "platform": "windows", "root_path": guest_mount_root, "target": {"app_path": str(tmp_path / "guest-notepad.exe")}}),
                encoding="utf-8",
            )
        (staging_dir / "done.marker").touch()
        (staging_dir / "cleanup.marker").touch()
        (staging_dir / "exit_code.txt").write_text("0", encoding="ascii")
        return 0, {"type": "result", "result": {"run_id": run_id, "report_path": str(host_mount_root / run.relative_to(mirrored_root) / "report.html")}}, ""

    monkeypatch.setattr(runner, "_stream_and_collect_guest_result", collect)
    outcomes = [runner.execute_in_windows_sandbox(runner.SandboxCommandSpec("quick_test_run", tmp_path, "jsonl", True, goal="verify", user_config_root=user_root, cli_wsb=True)) for _ in range(2)]

    assert len(set(directories)) == 2
    for index, outcome in enumerate(outcomes, 1):
        run_id = f"iteration-{index}"
        assert outcome.terminal_record["result"]["run_id"] == run_id
        assert Path(outcome.terminal_record["result"]["report_path"]).read_text(encoding="utf-8") == run_id
    assert finished == [{"last_run_id": "iteration-1", "healthy": True}, {"last_run_id": "iteration-2", "healthy": True}]
    assert state_file.read_text(encoding="utf-8") == "verified host lease"
    assert any(host == staging / "quick-workspace" and writable for host, _, writable in shares)
    assert all(not state_file.is_relative_to(host) for host, _guest, writable in shares if writable)


def test_legacy_warm_workspace_cannot_expose_the_lease_file(monkeypatch, tmp_path):
    user_root = tmp_path / "user"
    quick_root = user_root / "quick-test"
    quick_root.mkdir(parents=True)
    lease_file = quick_root / "wsb-sandbox.json"
    lease_file.touch()
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(runner, "_resolve_wsb_executable", lambda: Path("wsb.exe"))
    monkeypatch.setattr(runner, "_resolve_initialized_host_workspace", lambda *_: (quick_root, "quick-test"))
    monkeypatch.setattr(runner, "_wsb_slot", lambda *_: pytest.fail("the lease file must be excluded before attaching to a legacy Workspace"))
    spec = runner.SandboxCommandSpec("case_test", quick_root, "json", True, user_config_root=user_root, cli_wsb=True)
    with pytest.raises(ApplicationError, match="private host FSQ state"):
        runner.execute_in_windows_sandbox(spec)
    assert lease_file.is_file()


def test_cli_wsb_opt_in_excludes_other_callers(monkeypatch):
    specs = []

    def execute(spec, **_):
        specs.append(spec)
        return runner.SandboxExecutionOutcome(0, {"type": "result", "result": {"status": "success"}}, "")

    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", execute)
    result = CliRunner().invoke(main, ["--output", "json", "case", "test", "fixture.fsq.yaml", "--platform", "windows", "--sandbox", "wsb"])
    assert result.exit_code == 0, result.output
    assert specs[0].cli_wsb is True
    assert not runner.SandboxCommandSpec("quick_test_run", Path.cwd(), "human", False).cli_wsb


def test_cancelled_batch_does_not_start_a_vm_after_waiting_for_the_slot(monkeypatch, tmp_path):
    cancelled = False

    @contextlib.contextmanager
    def wait_for_slot():
        nonlocal cancelled
        cancelled = True
        yield

    monkeypatch.setattr(runner, "slot_lock", wait_for_slot)
    monkeypatch.setattr(runner, "_require_wsb_executable", lambda: Path("wsb.exe"))
    monkeypatch.setattr(runner, "_prepare_quick_test_host_root", lambda *_: pytest.fail("a cancelled batch cannot prepare a guest"))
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
    with CliRunner().isolated_filesystem(temp_dir=tmp_path):
        result = CliRunner().invoke(main, ["--output", "json", "doctor", "--platform", "windows", "--sandbox", "wsb"])
    message = json.loads(result.output)
    assert message["type"] == "result"
    assert any("managed Sandbox state could not be reconciled" in warning for warning in message["result"]["warnings"])
    assert any(platform["platform"] == "windows" for platform in message["result"]["platforms"])


@pytest.mark.parametrize(("cli_wsb", "stop_succeeds", "recorded"), [(False, True, False), (True, True, False), (True, False, False), (True, True, True)])
def test_disposable_replay_keeps_lease_private_and_publishes_only_after_stop(monkeypatch, tmp_path, cli_wsb, stop_succeeds, recorded):
    user_root = tmp_path / "user"
    quick_root = user_root / "quick-test"
    quick_root.mkdir(parents=True)
    lease_file = quick_root / "wsb-sandbox.json"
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
    staging_root.mkdir()
    monkeypatch.setattr(runner, "tempfile", SimpleNamespace(mkdtemp=lambda **_: str(staging_root)))
    running = False
    sandbox_id = "00000000-0000-0000-0000-000000000001"

    def start(*args, **kwargs):
        nonlocal running
        running = True
        return sandbox_id

    shares = {}
    monkeypatch.setattr(runner, "_require_wsb_executable", lambda: Path("wsb.exe"))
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
        inputs = staging_dir / "case_src/run_inputs/existing-run" if recorded else shares[guest_mount_root]
        assert (inputs / case.name).is_file()
        assert (inputs / "child.fsq.yaml").is_file()
        if recorded:
            assert not (inputs / "recording.json").exists()
            assert not (shares[guest_mount_root] / ".fsq/runs/windows/existing-run").exists()
        assert not any(lease_file.is_relative_to(host) for host in shares.values())
        suite = shares[guest_mount_root] / ".fsq" / "suites" / "one"
        suite.mkdir(parents=True)
        (suite / "suite-result.json").touch()
        return 0, {"type": "result", "result": {"suite_result_path": str(host_mount_root / suite.relative_to(shares[guest_mount_root]) / "suite-result.json")}}, ""

    monkeypatch.setattr(runner, "_run_wsb_command", command)
    monkeypatch.setattr(runner, "_share_wsb_folder", lambda _, __, host, guest, *, writable: shares.update({guest: host}) if writable else None)
    monkeypatch.setattr(runner, "_stream_and_collect_guest_result", collect)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(poll=lambda: 0, wait=lambda timeout: 0))
    spec = runner.SandboxCommandSpec("quick_test_replay", tmp_path, "json", True, case_path=case, user_config_root=user_root, cli_wsb=cli_wsb)
    if stop_succeeds:
        outcome = runner.execute_in_windows_sandbox(spec)
        assert outcome.exit_code == 0
        assert Path(outcome.terminal_record["result"]["suite_result_path"]).is_file()
        assert not staging_root.exists()
    else:
        with pytest.raises(ApplicationError, match="still running"):
            runner.execute_in_windows_sandbox(spec)
        assert not (quick_root / ".fsq" / "suites").exists()
        assert (staging_root / "workspace/.fsq/suites/one/suite-result.json").is_file()
        assert not (staging_root / "user_cfg").exists()
    assert lease_file.read_text(encoding="utf-8") == "invalid lease must not become guest-writable"
