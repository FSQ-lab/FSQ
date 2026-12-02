# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from click.testing import CliRunner

from fsq_agent.adapters.cli import main
from fsq_agent.adapters.cli._windows_sandbox import (
    SandboxCommandSpec,
    SandboxExecutionOutcome,
    _rebase_guest_paths,
    execute_in_windows_sandbox,
)
from fsq_agent.application import ApplicationError
from fsq_agent.config import (
    WindowsWorkspaceTarget,
    WorkspacePlatformCreateInput,
    create_workspace_at_root,
    list_workspace_registry,
    load_user_provider_config,
    save_openai_provider,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


@pytest.mark.parametrize(
    ("command_args", "expected_operation"),
    [
        (["case", "create", "--platform", "web", "--goal", "Verify heading", "--sandbox", "wsb"], "case.create"),
        (["case", "create", "--platform", "ios", "--goal", "Verify heading", "--sandbox", "wsb"], "case.create"),
        (["case", "test", "sample.fsq.yaml", "--platform", "android", "--sandbox", "wsb"], "case.test"),
        (["quick-test", "run", "--platform", "macos", "--goal", "Verify Calculator", "--sandbox", "wsb"], "quick-test.run"),
        (["quick-test", "run", "--platform", "web", "--target-id", "chrome", "--goal", "Verify heading", "--sandbox", "wsb"], "quick-test.run"),
        (["quick-test", "context", "--platform", "web", "--sandbox", "wsb"], "quick-test.context"),
        (["quick-test", "context", "--platform", "android", "--sandbox", "wsb"], "quick-test.context"),
        (["quick-test", "context", "--platform", "macos", "--sandbox", "wsb"], "quick-test.context"),
        (["quick-test", "context", "--platform", "ios", "--sandbox", "wsb"], "quick-test.context"),
    ],
)
def test_sandbox_flag_rejects_non_windows_platforms_with_exit_2(monkeypatch: pytest.MonkeyPatch, command_args: list[str], expected_operation: str) -> None:
    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", lambda *a, **k: pytest.fail("Non-windows sandbox must fail static validation"))
    result = CliRunner().invoke(main, ["--output", "json", "--non-interactive", *command_args])
    assert result.exit_code == 2, result.output
    record = json.loads(result.output)
    assert record["type"] == "error"
    assert record["operation"] == expected_operation
    assert record["error"]["category"] == "request_validation"
    assert "--platform windows" in record["error"]["message"]


@pytest.mark.parametrize(
    ("command_args", "expected_operation"),
    [
        (["doctor", "--sandbox"], "doctor"),
        (["doctor", "--sandbox", "hyperv"], "doctor"),
        (["quick-test", "context", "--platform", "windows", "--sandbox"], "quick-test.context"),
        (["quick-test", "context", "--platform", "windows", "--sandbox", "tart"], "quick-test.context"),
        (["quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox"], "quick-test.run"),
        (["quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "utm"], "quick-test.run"),
        (["case", "create", "--platform", "windows", "--goal", "Open Notepad", "--sandbox"], "case.create"),
        (["case", "create", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "unknown"], "case.create"),
        (["case", "test", "sample.fsq.yaml", "--platform", "windows", "--sandbox"], "case.test"),
        (["case", "test", "sample.fsq.yaml", "--platform", "windows", "--sandbox", "unknown"], "case.test"),
    ],
)
def test_sandbox_option_rejects_missing_or_unknown_backend_with_exit_2(monkeypatch: pytest.MonkeyPatch, command_args: list[str], expected_operation: str) -> None:
    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", lambda *a, **k: pytest.fail("Invalid --sandbox backend must fail static validation"))
    result = CliRunner().invoke(main, ["--output", "json", "--non-interactive", *command_args])
    assert result.exit_code == 2, result.output
    record = json.loads(result.output)
    assert record["type"] == "error"
    assert record["operation"] == expected_operation
    assert record["error"]["category"] == "request_validation"


def test_sandbox_flag_rejects_ios_udid_on_windows_case_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", lambda *a, **k: pytest.fail("Should reject --udid before sandbox start"))
    for subcmd in (
        ["case", "create", "--platform", "windows", "--goal", "Test", "--udid", "sim-1", "--sandbox", "wsb"],
        ["case", "test", "a.fsq.yaml", "--platform", "windows", "--udid", "sim-1", "--sandbox", "wsb"],
    ):
        result = CliRunner().invoke(main, ["--output", "json", *subcmd])
        assert result.exit_code == 2
        record = json.loads(result.output)
        assert record["type"] == "error"
        assert "--udid" in record["error"]["message"]


def test_cli_delegates_windows_commands_to_sandbox_and_emits_single_terminal_record(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen_specs: list[SandboxCommandSpec] = []

    def fake_execute(spec: SandboxCommandSpec, *, event_callback=None, timeout_seconds: float = 1800.0) -> SandboxExecutionOutcome:
        seen_specs.append(spec)
        if event_callback is not None:
            event_callback({"phase": "running", "message": "Executing inside Sandbox"})
        report_path = str(tmp_path / ".fsq" / "runs" / "windows" / "run-1" / "report.html")
        if spec.kind == "case_test":
            payload = {
                "type": "result",
                "status": "success",
                "result": {
                    "status": "success",
                    "summary": "Notepad verified.",
                    "report_path": report_path,
                    "suggestion_path": None,
                    "candidate_case_path": None,
                    "warnings": [],
                },
            }
        else:
            payload = {
                "type": "result",
                "status": "success",
                "result": {
                    "status": "success",
                    "run_id": "run-1",
                    "report_path": report_path,
                    "warnings": [],
                },
            }
        return SandboxExecutionOutcome(exit_code=0, terminal_record=payload, stderr_text="")

    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", fake_execute)

    qt_res = CliRunner().invoke(
        main,
        ["--output", "jsonl", "--non-interactive", "quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "WSB"],
    )
    assert qt_res.exit_code == 0, qt_res.output
    qt_records = [json.loads(line) for line in qt_res.output.splitlines()]
    assert [r["type"] for r in qt_records] == ["event", "result"]
    assert {r["operation"] for r in qt_records} == {"quick-test.run"}
    assert seen_specs[-1].kind == "quick_test_run"
    assert seen_specs[-1].goal == "Open Notepad"

    cc_res = CliRunner().invoke(
        main,
        ["--output", "jsonl", "case", "create", "--platform", "windows", "--goal", "Verify Notepad", "--name", "notepad-smoke", "--sandbox", "wsb"],
    )
    assert cc_res.exit_code == 0, cc_res.output
    cc_records = [json.loads(line) for line in cc_res.output.splitlines()]
    assert [r["type"] for r in cc_records] == ["event", "result"]
    assert {r["operation"] for r in cc_records} == {"case.create"}
    assert seen_specs[-1].kind == "case_create"
    assert seen_specs[-1].case_name == "notepad-smoke"

    ct_res = CliRunner().invoke(
        main,
        ["--output", "human", "case", "test", "notepad-smoke.fsq.yaml", "--platform", "windows", "--suggest", "--sandbox", "wsb"],
    )
    assert ct_res.exit_code == 0, ct_res.output
    assert "Case success: Notepad verified." in ct_res.output
    assert "Source Case was not modified." in ct_res.output
    assert seen_specs[-1].kind == "case_test"
    assert seen_specs[-1].suggest is True


def test_rebase_guest_paths_rewrites_workspace_and_quick_test_prefixes(tmp_path: Path) -> None:
    host_ws = tmp_path / "my-workspace"
    payload = {
        "type": "result",
        "result": {
            "root_path": r"C:\fsq_workspace",
            "report_path": r"C:\fsq_workspace\.fsq\runs\windows\20261125\report.html",
            "slash_path": "C:/fsq_workspace/cases/windows/notepad.fsq.yaml",
            "untouched": r"C:\Windows\System32\notepad.exe",
        },
    }
    rebased = _rebase_guest_paths(payload, guest_mount_root=r"C:\fsq_workspace", host_mount_root=host_ws)
    assert isinstance(rebased, dict)
    res = rebased["result"]
    assert res["root_path"] == str(host_ws)
    assert res["report_path"] == str(host_ws) + r"\.fsq\runs\windows\20261125\report.html"
    assert res["slash_path"] == str(host_ws).replace("\\", "/") + "/cases/windows/notepad.fsq.yaml"
    assert res["untouched"] == r"C:\Windows\System32\notepad.exe"


def test_execute_in_windows_sandbox_rejects_non_win32_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "darwin")
    with pytest.raises(ApplicationError) as exc_info:
        execute_in_windows_sandbox(
            SandboxCommandSpec(
                kind="quick_test_run",
                current_directory=tmp_path,
                output_format="json",
                non_interactive=True,
                goal="Open Notepad",
            )
        )
    assert exc_info.value.category.value == "unavailable"


def _create_fake_python_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    fake_windir = tmp_path / "EmptyWindows"
    (fake_windir / "System32").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))

    fake_py_base = tmp_path / "pybase"
    fake_py_base.mkdir(exist_ok=True)
    (fake_py_base / "python.exe").write_text("stub", encoding="utf-8")
    for dll_name in ("mfc140u.dll", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        (fake_py_base / dll_name).write_bytes(b"stub-dll")
    fake_site = tmp_path / "site-packages"
    fake_site.mkdir(exist_ok=True)
    return fake_py_base, fake_site


def test_execute_in_windows_sandbox_orchestrates_mounts_rewrites_and_restores_workspace_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user_root = tmp_path / "host_user_fsq"
    save_openai_provider(api_key="sk-real-secret-test-key", model="gpt-4.1", user_config_root=user_root)

    fake_app = tmp_path / "notepad.exe"
    fake_app.write_text("stub", encoding="utf-8")

    ws_root = tmp_path / "ws"
    ws_root.mkdir(parents=True, exist_ok=True)
    create_workspace_at_root(
        name="demo-win",
        root_path=ws_root,
        platforms=[
            WorkspacePlatformCreateInput(
                platform="windows",
                target=WindowsWorkspaceTarget(app_path=str(fake_app), window_title_re=".*Notepad.*"),
            )
        ],
        user_config_root=user_root,
    )
    case_file = ws_root / "cases" / "windows" / "smoke.fsq.yaml"
    case_file.parent.mkdir(parents=True, exist_ok=True)
    case_file.write_text("name: smoke\nplatform: windows\nsteps: []\n", encoding="utf-8")

    win_cfg_path = ws_root / ".fsq" / "config" / "config.windows.yaml"
    original_cfg_bytes = win_cfg_path.read_bytes()

    fake_wsb = tmp_path / "wsb.exe"
    fake_wsb.write_text("stub", encoding="utf-8")
    fake_py_base, fake_site = _create_fake_python_env(tmp_path, monkeypatch)
    wsb_calls: list[list[str]] = []
    observed_cfg_root_during_share: list[str] = []
    observed_snapshot_provider: list[object] = []

    def fake_run_wsb(wsb_executable: Path, args: Sequence[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
        wsb_calls.append(list(args))
        verb = args[0]
        if verb == "list":
            return subprocess.CompletedProcess(args, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")
        if verb == "start":
            return subprocess.CompletedProcess(args, 0, stdout='{"Id": "sandbox-guid-123"}', stderr="")
        if verb == "share":
            if "-s" in args and args[args.index("-s") + 1] == r"C:\Users\WDAGUtilityAccount\fsq-workspace":
                loaded = yaml.safe_load(win_cfg_path.read_text(encoding="utf-8"))
                observed_cfg_root_during_share.append(loaded["root_path"])
            if "-s" in args and args[args.index("-s") + 1] == r"C:\fsq_user_cfg":
                snap_dir = Path(args[args.index("-f") + 1])
                snap_doc = yaml.safe_load((snap_dir / "config.yaml").read_text(encoding="utf-8"))
                observed_snapshot_provider.append(snap_doc)
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    class DummyProc:
        def __init__(self, args: Sequence[str]) -> None:
            self.args = list(args)
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode or 0

    def fake_popen(args: Sequence[str], **kwargs):
        if "exec" in args and "ExistingLogin" in args:
            # Locate staging dir from recorded share call
            share_call = next(c for c in wsb_calls if c[0] == "share" and c[c.index("-s") + 1] == r"C:\fsq_sandbox")
            staging = Path(share_call[share_call.index("-f") + 1])
            lines = [
                json.dumps({"type": "event", "event": {"phase": "running", "path": r"C:\Users\WDAGUtilityAccount\fsq-workspace\cases\windows\smoke.fsq.yaml"}}),
                json.dumps(
                    {
                        "type": "result",
                        "status": "success",
                        "result": {
                            "status": "success",
                            "summary": "Passed",
                            "report_path": r"C:\Users\WDAGUtilityAccount\fsq-workspace\.fsq\runs\windows\r1\report.html",
                        },
                    }
                ),
            ]
            (staging / "guest_stdout.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            (staging / "exit_code.txt").write_text("0", encoding="utf-8")
            (staging / "done.marker").write_text("done\n", encoding="utf-8")
        return DummyProc(args)

    stopped_ids: list[str] = []
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._resolve_wsb_executable", lambda: fake_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._discover_python_mounts", lambda: (fake_py_base, fake_site, tmp_path / "pkg"))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._run_wsb_command", fake_run_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._find_sandbox_client_hwnd", lambda: 12345)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._send_window_to_bottom_restore_foreground", lambda hwnd, fg: None)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.Popen", fake_popen)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._stop_sandbox_instance", lambda wsb, sid: stopped_ids.append(sid))

    events: list[dict[str, object]] = []
    outcome = execute_in_windows_sandbox(
        SandboxCommandSpec(
            kind="case_test",
            current_directory=ws_root,
            output_format="jsonl",
            non_interactive=True,
            case_path=Path("smoke.fsq.yaml"),
            user_config_root=user_root,
        ),
        event_callback=events.append,
    )

    assert outcome.exit_code == 0
    assert observed_cfg_root_during_share == [r"C:\Users\WDAGUtilityAccount\fsq-workspace"]
    assert win_cfg_path.read_bytes() == original_cfg_bytes
    assert stopped_ids == ["sandbox-guid-123"]
    assert len(events) == 1
    assert events[0]["path"] == str(ws_root) + r"\cases\windows\smoke.fsq.yaml"
    assert outcome.terminal_record is not None
    assert outcome.terminal_record["result"]["report_path"] == str(ws_root) + r"\.fsq\runs\windows\r1\report.html"
    assert observed_snapshot_provider[0]["workspaces"] == [{"name": "demo-win", "root_path": r"C:\Users\WDAGUtilityAccount\fsq-workspace"}]
    # Host user config remains untouched
    assert [e.name for e in list_workspace_registry(user_root)] == ["demo-win"]
    assert load_user_provider_config(user_root).provider.model == "gpt-4.1"


@pytest.mark.parametrize("concurrent_seed", [False, True])
def test_quick_test_sandbox_registers_quick_test_workspace_on_host_and_rewrites_root_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, concurrent_seed: bool) -> None:
    from fsq_agent.config import WindowsWorkspaceTarget, load_quick_test_workspace_settings, workspace_revision

    user_root = tmp_path / "host_user_fsq"
    save_openai_provider(api_key="sk-real-secret-test-key", model="gpt-4.1", user_config_root=user_root)
    target_path = tmp_path / "notepad.exe"
    if concurrent_seed:
        target_path.touch()

    fake_wsb = tmp_path / "wsb.exe"
    fake_wsb.write_text("stub", encoding="utf-8")
    fake_py_base, fake_site = _create_fake_python_env(tmp_path, monkeypatch)
    wsb_calls: list[list[str]] = []

    def fake_run_wsb(wsb_executable: Path, args: Sequence[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
        wsb_calls.append(list(args))
        if args[0] == "list":
            return subprocess.CompletedProcess(args, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")
        if args[0] == "start":
            return subprocess.CompletedProcess(args, 0, stdout='{"Id": "sandbox-qt-1"}', stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    class DummyProc:
        def poll(self) -> int | None:
            return 0

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    real_popen = subprocess.Popen

    def fake_popen(args: Sequence[str], **kwargs):
        if args[0] == "attrib":
            return real_popen(args, **kwargs)
        if "exec" in args and "ExistingLogin" in args:
            if concurrent_seed:
                load_quick_test_workspace_settings("windows", WindowsWorkspaceTarget(app_path=target_path, window_title_re="native writer"), user_root)
            share_call = next(c for c in wsb_calls if c[0] == "share" and c[c.index("-s") + 1] == r"C:\fsq_sandbox")
            staging = Path(share_call[share_call.index("-f") + 1])
            share = next(c for c in wsb_calls if c[0] == "share" and c[c.index("-s") + 1] == r"C:\Users\WDAGUtilityAccount\.fsq\quick-test")
            qt_host_root = Path(share[share.index("-f") + 1])
            win_cfg = qt_host_root / ".fsq" / "config" / "config.windows.yaml"
            win_cfg.parent.mkdir(parents=True, exist_ok=True)
            win_cfg.write_text(
                yaml.safe_dump(
                    {
                        "version": 2,
                        "name": "quick-test",
                        "platform": "windows",
                        "root_path": r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
                        "target": {"app_path": str(target_path), "window_title_re": ".*Notepad.*"},
                    },
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            (staging / "guest_stdout.jsonl").write_text(
                json.dumps(
                    {
                        "type": "result",
                        "status": "success",
                        "result": {
                            "status": "success",
                            "root_path": r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
                            "platform_revision": "guest-revision",
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (staging / "exit_code.txt").write_text("0", encoding="utf-8")
            (staging / "done.marker").write_text("done\n", encoding="utf-8")
        return DummyProc()

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._resolve_wsb_executable", lambda: fake_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._discover_python_mounts", lambda: (fake_py_base, fake_site, None))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._run_wsb_command", fake_run_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._find_sandbox_client_hwnd", lambda: 999)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._send_window_to_bottom_restore_foreground", lambda hwnd, fg: None)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.Popen", fake_popen)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._stop_sandbox_instance", lambda wsb, sid: None)

    outcome = execute_in_windows_sandbox(
        SandboxCommandSpec(
            kind="quick_test_run",
            current_directory=tmp_path,
            output_format="json",
            non_interactive=True,
            goal="Open Notepad",
            user_config_root=user_root,
        )
    )

    assert outcome.exit_code == 0
    qt_host_root = (user_root / "quick-test").resolve()
    assert outcome.terminal_record["result"]["root_path"] == str(qt_host_root)
    config_path = qt_host_root / ".fsq" / "config" / "config.windows.yaml"
    saved_win_cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved_win_cfg["root_path"] == str(qt_host_root)
    assert saved_win_cfg["target"]["window_title_re"] == ("native writer" if concurrent_seed else ".*Notepad.*")
    assert outcome.terminal_record["result"]["platform_revision"] == ("guest-revision" if concurrent_seed else workspace_revision(config_path))
    assert (qt_host_root / "cases" / "windows").is_dir()
    assert (qt_host_root / "knowledge" / "windows").is_dir()
    entries = list_workspace_registry(user_root)
    assert [(e.name, e.root_path.resolve()) for e in entries] == [("quick-test", qt_host_root)]


def test_ensure_no_running_sandboxes_rejects_non_json_and_active_instances(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _ensure_no_running_sandboxes

    fake_wsb = tmp_path / "wsb.exe"
    fake_wsb.write_text("stub", encoding="utf-8")

    monkeypatch.setattr(
        "fsq_agent.adapters.cli._windows_sandbox._run_wsb_command",
        lambda *a, **k: subprocess.CompletedProcess(a[1], 0, stdout="not-json-output", stderr=""),
    )
    with pytest.raises(ApplicationError) as bad_json_exc:
        _ensure_no_running_sandboxes(fake_wsb)
    assert bad_json_exc.value.category.value == "unavailable"
    assert bad_json_exc.value.details.get("stage") == "list"

    monkeypatch.setattr(
        "fsq_agent.adapters.cli._windows_sandbox._run_wsb_command",
        lambda *a, **k: subprocess.CompletedProcess(a[1], 0, stdout='{"WindowsSandboxEnvironments": [{"Id": "abc"}]}', stderr=""),
    )
    with pytest.raises(ApplicationError) as running_exc:
        _ensure_no_running_sandboxes(fake_wsb)
    assert running_exc.value.category.value == "unavailable"
    assert running_exc.value.details.get("running_count") == 1


def test_rewrite_workspace_config_raises_application_error_on_malformed_yaml(tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _rewrite_workspace_config_root_path

    cfg = tmp_path / "config.windows.yaml"
    cfg.write_text("version: [unclosed\n", encoding="utf-8")
    with pytest.raises(ApplicationError) as exc_info:
        _rewrite_workspace_config_root_path(cfg, r"C:\Users\WDAGUtilityAccount\fsq-workspace")
    assert exc_info.value.code.value == "configuration.invalid"
    assert exc_info.value.category.value == "workspace_configuration"

    cfg.write_text("- not-a-mapping\n", encoding="utf-8")
    with pytest.raises(ApplicationError) as non_dict_exc:
        _rewrite_workspace_config_root_path(cfg, r"C:\Users\WDAGUtilityAccount\fsq-workspace")
    assert non_dict_exc.value.code.value == "configuration.invalid"
    assert non_dict_exc.value.category.value == "workspace_configuration"


def test_restore_host_workspace_config_raises_application_error_on_os_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _restore_host_workspace_config

    cfg = tmp_path / "config.windows.yaml"
    cfg.write_text("root_path: guest\n", encoding="utf-8")

    def boom(*_args, **_kwargs) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._atomic_write_bytes", boom)
    with pytest.raises(ApplicationError) as exc_info:
        _restore_host_workspace_config(win_cfg_path=cfg, original_bytes=b"root_path: host\n", host_mount_root=tmp_path)
    assert exc_info.value.category.value == "internal"
    assert exc_info.value.details.get("config_path") == str(cfg)


def test_prepare_guest_user_config_snapshot_preserves_malformed_host_config(tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _prepare_guest_user_config_snapshot

    host_user_root = tmp_path / "host_fsq"
    host_user_root.mkdir()
    bad_yaml = "provider: [unclosed\n"
    (host_user_root / "config.yaml").write_text(bad_yaml, encoding="utf-8")

    snapshot_dir = tmp_path / "snap"
    with pytest.raises(ApplicationError) as exc_info:
        _prepare_guest_user_config_snapshot(
            host_user_root=host_user_root,
            snapshot_dir=snapshot_dir,
            workspace_name="demo",
            guest_mount_root=r"C:\Users\WDAGUtilityAccount\fsq-workspace",
            include_workspace_entry=True,
        )
    assert exc_info.value.code.value == "configuration.invalid"
    assert exc_info.value.category.value == "configuration"


def test_external_case_copies_single_file_and_rebases_guest_case_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    user_root = tmp_path / "host_user_fsq"
    save_openai_provider(api_key="sk-real-secret-test-key", model="gpt-4.1", user_config_root=user_root)

    fake_app = tmp_path / "notepad.exe"
    fake_app.write_text("stub", encoding="utf-8")

    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    create_workspace_at_root(
        name="demo-win",
        root_path=ws_root,
        platforms=[
            WorkspacePlatformCreateInput(
                platform="windows",
                target=WindowsWorkspaceTarget(app_path=str(fake_app), window_title_re=".*Notepad.*"),
            )
        ],
        user_config_root=user_root,
    )

    external_dir = tmp_path / "external_dir"
    external_dir.mkdir()
    external_case = external_dir / "ext.fsq.yaml"
    external_case.write_text("name: ext\nplatform: windows\nsteps: []\n", encoding="utf-8")
    unrelated_secret = external_dir / "secret.txt"
    unrelated_secret.write_text("do-not-mount-parent", encoding="utf-8")

    fake_wsb = tmp_path / "wsb.exe"
    fake_wsb.write_text("stub", encoding="utf-8")
    fake_py_base, fake_site = _create_fake_python_env(tmp_path, monkeypatch)
    wsb_calls: list[list[str]] = []
    shared_host_paths: list[str] = []

    def fake_run_wsb(wsb_executable: Path, args: Sequence[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
        wsb_calls.append(list(args))
        if args[0] == "list":
            return subprocess.CompletedProcess(args, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")
        if args[0] == "start":
            return subprocess.CompletedProcess(args, 0, stdout='{"Id": "sandbox-ext-1"}', stderr="")
        if args[0] == "share":
            shared_host_paths.append(args[args.index("-f") + 1])
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    class DummyProc:
        def __init__(self) -> None:
            self.waited = False

        def poll(self) -> int | None:
            return 0

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            self.waited = True
            return 0

    def fake_popen(args: Sequence[str], **kwargs):
        if "exec" in args and "ExistingLogin" in args:
            share_call = next(c for c in wsb_calls if c[0] == "share" and c[c.index("-s") + 1] == r"C:\fsq_sandbox")
            staging = Path(share_call[share_call.index("-f") + 1])
            assert (staging / "case_src" / "ext.fsq.yaml").is_file()
            assert not (staging / "case_src" / "secret.txt").exists()
            (staging / "guest_stdout.jsonl").write_text(
                json.dumps(
                    {
                        "type": "result",
                        "status": "success",
                        "result": {
                            "status": "success",
                            "case_path": r"C:\fsq_sandbox\case_src\ext.fsq.yaml",
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (staging / "exit_code.txt").write_text("0", encoding="utf-8")
            (staging / "done.marker").write_text("done\n", encoding="utf-8")
        return DummyProc()

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._resolve_wsb_executable", lambda: fake_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._discover_python_mounts", lambda: (fake_py_base, fake_site, None))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._run_wsb_command", fake_run_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._find_sandbox_client_hwnd", lambda: 123)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._send_window_to_bottom_restore_foreground", lambda hwnd, fg: None)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.Popen", fake_popen)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._stop_sandbox_instance", lambda wsb, sid: None)

    outcome = execute_in_windows_sandbox(
        SandboxCommandSpec(
            kind="case_test",
            current_directory=ws_root,
            output_format="json",
            non_interactive=True,
            case_path=external_case,
            user_config_root=user_root,
        )
    )

    assert str(external_dir.resolve()) not in shared_host_paths
    assert outcome.terminal_record is not None
    assert outcome.terminal_record["result"]["case_path"] == str(external_case.resolve())


def test_stream_and_collect_incremental_offset_and_bootstrap_diagnostics(tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _stream_and_collect_guest_result

    staging = tmp_path / "staging"
    staging.mkdir()
    stdout_path = staging / "guest_stdout.jsonl"
    done_marker = staging / "done.marker"
    exit_code_path = staging / "exit_code.txt"

    # Test partial line followed by completion across incremental polls
    class SteppingProc:
        def __init__(self) -> None:
            self.polls = 0

        def poll(self) -> int | None:
            self.polls += 1
            if self.polls == 1:
                stdout_path.write_text('{"type": "event", "event": {"phase": "p1"}}\n{"type": "res', encoding="utf-8")
            elif self.polls == 2:
                with stdout_path.open("a", encoding="utf-8") as handle:
                    handle.write('ult", "status": "success", "result": {"status": "success"}}\n')
                exit_code_path.write_text("0", encoding="utf-8")
                done_marker.write_text("done\n", encoding="utf-8")
                return 0
            return None

    seen_events: list[dict[str, object]] = []
    code, record, _stderr = _stream_and_collect_guest_result(
        staging_dir=staging,
        exec_proc=SteppingProc(),  # type: ignore[arg-type]
        host_mount_root=tmp_path,
        guest_mount_root=r"C:\Users\WDAGUtilityAccount\fsq-workspace",
        event_callback=seen_events.append,
        timeout_seconds=10.0,
    )
    assert code == 0
    assert seen_events == [{"phase": "p1"}]
    assert record is not None
    assert record["type"] == "result"

    # Test abnormal termination emits safe exception type & presence flags without raw exception text/stderr
    staging_err = tmp_path / "staging_err"
    staging_err.mkdir()
    (staging_err / "bootstrap_error.txt").write_text("RuntimeError: secret-token-should-not-leak\n", encoding="utf-8")
    (staging_err / "guest_stderr.log").write_text("Traceback: raw stderr\n", encoding="utf-8")

    class DeadProc:
        def poll(self) -> int | None:
            return 1

    with pytest.raises(ApplicationError) as exc_info:
        _stream_and_collect_guest_result(
            staging_dir=staging_err,
            exec_proc=DeadProc(),  # type: ignore[arg-type]
            host_mount_root=tmp_path,
            guest_mount_root=r"C:\Users\WDAGUtilityAccount\fsq-workspace",
            event_callback=None,
            timeout_seconds=10.0,
        )
    assert exc_info.value.details.get("bootstrap_exception_type") == "RuntimeError"
    assert exc_info.value.details.get("has_guest_stderr") is True
    assert "secret-token-should-not-leak" not in json.dumps(exc_info.value.details)
    assert "raw stderr" not in json.dumps(exc_info.value.details)


@pytest.mark.parametrize(("interrupt", "completed_before_interrupt"), [(False, False), (True, False), (True, True)])
def test_warm_cancellation_waits_for_guest_finalized_run(tmp_path: Path, interrupt: bool, completed_before_interrupt: bool) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _stream_and_collect_guest_result

    status = "success" if completed_before_interrupt else "cancelled"
    expected_exit = 0 if completed_before_interrupt else 130
    result = {"type": "result", "result": {"status": status, "run_id": "original-run", "report_path": r"C:\mirror\report.html"}}
    stdout = tmp_path / "guest_stdout.jsonl"
    if completed_before_interrupt:
        stdout.write_text(json.dumps(result) + "\n", encoding="utf-8")

    def request_cancel() -> bool:
        if interrupt:
            raise KeyboardInterrupt
        return True

    class Guest:
        def poll(self):
            if not (tmp_path / "cancel.marker").is_file():
                return None
            if not completed_before_interrupt:
                stdout.write_text(json.dumps(result) + "\n", encoding="utf-8")
            (tmp_path / "exit_code.txt").write_text(str(expected_exit), encoding="ascii")
            (tmp_path / "done.marker").touch()
            return expected_exit

    code, terminal, _ = _stream_and_collect_guest_result(
        staging_dir=tmp_path,
        exec_proc=Guest(),  # type: ignore[arg-type]
        host_mount_root=tmp_path,
        guest_mount_root=r"C:\mirror",
        event_callback=None,
        cancel_check=request_cancel,
        cooperative_cancel=True,
        timeout_seconds=5,
    )
    assert code == expected_exit
    assert terminal is not None
    assert terminal["result"] == {"status": status, "run_id": "original-run", "report_path": str(tmp_path / "report.html")}


@pytest.mark.parametrize(
    ("listed_id", "message"),
    [("00000000-0000-0000-0000-000000000001", "still running"), ("", "could not be verified"), ("invalid-id", "could not be verified")],
)
def test_disposable_stop_requires_verified_guest_exit(monkeypatch: pytest.MonkeyPatch, listed_id: str, message: str) -> None:
    from fsq_agent.adapters.cli import _windows_sandbox as runner

    def run(_executable, args, **_):
        if args[0] == "stop":
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 0, json.dumps({"WindowsSandboxEnvironments": [{"Id": listed_id}]}), "")

    monkeypatch.setattr(runner, "_run_wsb_command", run)
    with pytest.raises(ApplicationError, match=message):
        runner._stop_sandbox_instance(Path("wsb.exe"), "00000000-0000-0000-0000-000000000001")


def test_emit_sandbox_outcome_preserves_guest_error_exit_code_and_rejects_malformed_record(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *a, **k: SandboxExecutionOutcome(
            exit_code=130,
            terminal_record={
                "type": "error",
                "error": {
                    "code": "internal.error",
                    "category": "internal",
                    "message": "Interrupted in guest.",
                },
            },
            stderr_text="guest trace",
        ),
    )
    res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "wsb"],
    )
    assert res.exit_code == 130, res.output
    payload = json.loads(res.output)
    assert payload["type"] == "error"
    assert payload["error"]["message"] == "Interrupted in guest."

    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *a, **k: SandboxExecutionOutcome(
            exit_code=0,
            terminal_record={"type": "unknown", "result": None},
            stderr_text="",
        ),
    )
    bad_res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "wsb"],
    )
    assert bad_res.exit_code == 5, bad_res.output
    bad_payload = json.loads(bad_res.output)
    assert bad_payload["type"] == "error"


def test_sitecustomize_source_guards_comtypes_and_uses_shared_mount_constants() -> None:
    from fsq_agent.adapters.cli._windows_sandbox import (
        _GUEST_OUT_DIR,
        _GUEST_QUICK_TEST_ROOT,
        _GUEST_SITE_PACKAGES,
        _GUEST_WORKSPACE_ROOT,
        _render_guest_bootstrap_source,
        _render_sitecustomize_source,
    )

    source = _render_sitecustomize_source()
    assert repr(_GUEST_WORKSPACE_ROOT) in source
    assert repr(_GUEST_QUICK_TEST_ROOT) in source
    assert repr(_GUEST_SITE_PACKAGES) in source
    assert "site.addsitedir(" in source
    assert "os.add_dll_directory(" in source
    assert "try:\n    import comtypes.client" in source
    compile(source, "sitecustomize.py", "exec")

    bootstrap = _render_guest_bootstrap_source()
    assert repr(_GUEST_OUT_DIR) in bootstrap
    compile(bootstrap, "guest_bootstrap.py", "exec")


def test_stage_runtime_dlls_uses_fallback_dirs_and_includes_pywin32_and_optional_dlls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _stage_sandbox_files

    fake_windir = tmp_path / "Windows"
    sys32 = fake_windir / "System32"
    sys32.mkdir(parents=True)
    (sys32 / "msvcp140.dll").write_bytes(b"msvcp")
    (sys32 / "concrt140.dll").write_bytes(b"concrt")

    py_base = tmp_path / "pybase"
    py_base.mkdir()
    (py_base / "vcruntime140.dll").write_bytes(b"vcr")
    (py_base / "vcruntime140_1.dll").write_bytes(b"vcr1")

    site_pkg = tmp_path / "site-packages"
    (site_pkg / "Pythonwin").mkdir(parents=True)
    (site_pkg / "Pythonwin" / "mfc140u.dll").write_bytes(b"mfc")
    (site_pkg / "pywin32_system32").mkdir(parents=True)
    (site_pkg / "pywin32_system32" / "pythoncom312.dll").write_bytes(b"pycom")
    (site_pkg / "pywin32_system32" / "pywintypes312.dll").write_bytes(b"pywin")

    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    staging = tmp_path / "staging"
    staging.mkdir()

    _stage_sandbox_files(
        staging_dir=staging,
        guest_cwd=r"C:\fsq_sandbox",
        guest_cli_args=["--output", "jsonl"],
        include_package_root=False,
        python_base=py_base,
        site_packages=site_pkg,
    )

    staged_names = {p.name.lower() for p in (staging / "vc_dlls").glob("*.dll")}
    assert {"mfc140u.dll", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll", "concrt140.dll", "pythoncom312.dll", "pywintypes312.dll"} <= staged_names
    setup_cmd = (staging / "_setup.cmd").read_text(encoding="ascii")
    assert "if exist" in setup_cmd.lower()


def test_stage_runtime_dlls_raises_unavailable_when_required_dll_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _stage_sandbox_files

    fake_windir = tmp_path / "EmptyWindows"
    (fake_windir / "System32").mkdir(parents=True)
    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))

    py_base = tmp_path / "pybase"
    py_base.mkdir()
    site_pkg = tmp_path / "site-packages"
    site_pkg.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()

    with pytest.raises(ApplicationError) as exc_info:
        _stage_sandbox_files(
            staging_dir=staging,
            guest_cwd=r"C:\fsq_sandbox",
            guest_cli_args=["--output", "jsonl"],
            include_package_root=False,
            python_base=py_base,
            site_packages=site_pkg,
        )
    assert exc_info.value.category.value == "unavailable"
    assert exc_info.value.details.get("stage") == "runtime_dlls"
    missing = exc_info.value.details.get("missing_dlls")
    assert isinstance(missing, list)
    assert "mfc140u.dll" in missing


def test_windows_sandbox_environment_prerequisites_ready_and_single_wsb_list_probe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.config import Settings
    from fsq_agent.environments import PlatformRuntimeService

    service = PlatformRuntimeService()
    settings = Settings(harness={"platform": "windows"})
    assert service.check_prerequisites(settings) == ()

    wsb_path = tmp_path / "System32" / "wsb.exe"
    wsb_path.parent.mkdir(parents=True)
    wsb_path.write_bytes(b"wsb")
    for dll_name in ("mfc140u.dll", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        (wsb_path.parent / dll_name).write_bytes(b"dll")

    py_base = tmp_path / "pybase"
    py_base.mkdir()
    (py_base / "python.exe").write_bytes(b"py")
    site_pkg = tmp_path / "site-packages"
    site_pkg.mkdir()

    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.base_prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.site.getsitepackages", lambda: [str(site_pkg)])
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.shutil.which", lambda name: str(wsb_path) if name in {"wsb.exe", "wsb"} else None)

    wsb_calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        wsb_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")

    monkeypatch.setattr("fsq_agent.environments.providers._windows.subprocess.run", fake_run)

    facts = service.check_prerequisites(settings, sandbox="wsb")
    assert [f.identifier for f in facts] == [
        "windows_sandbox_cli",
        "windows_sandbox_service",
        "windows_sandbox_slot",
        "windows_sandbox_runtime",
    ]
    assert all(f.status == "ready" for f in facts)
    assert wsb_calls == [[str(wsb_path.resolve()), "list", "--raw"]]

    app_exe = tmp_path / "notepad.exe"
    app_exe.write_bytes(b"exe")
    settings.harness.windows.app_path = app_exe
    ready, msg, _ = service.check_target_availability(settings, facts, sandbox="wsb")
    assert ready is True
    assert "available" in msg


def test_windows_sandbox_environment_prerequisites_busy_slot_and_missing_wsb(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.config import Settings
    from fsq_agent.environments import PlatformRuntimeService

    service = PlatformRuntimeService()
    settings = Settings(harness={"platform": "windows"})
    app_exe = tmp_path / "notepad.exe"
    app_exe.write_bytes(b"exe")
    settings.harness.windows.app_path = app_exe

    fake_windir = tmp_path / "WinNoWsb"
    (fake_windir / "System32").mkdir(parents=True)
    fake_localappdata = tmp_path / "EmptyLocalAppData"
    fake_localappdata.mkdir()
    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_localappdata))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.environments.providers._windows.shutil.which", lambda _name: None)

    missing_facts = service.check_prerequisites(settings, sandbox="wsb")
    by_id = {f.identifier: f for f in missing_facts}
    assert by_id["windows_sandbox_cli"].status == "unavailable"
    assert by_id["windows_sandbox_cli"].code == "windows.sandbox_cli_missing"
    assert "not installed or not enabled" in by_id["windows_sandbox_cli"].message
    assert 'Enable-WindowsOptionalFeature -FeatureName "Containers-DisposableClientVM" -All -Online' in (by_id["windows_sandbox_cli"].action or "")
    assert "nested virtualization" in (by_id["windows_sandbox_cli"].action or "").lower()
    assert "24H2" in (by_id["windows_sandbox_cli"].action or "")
    assert "launch Windows Sandbox once" in (by_id["windows_sandbox_cli"].action or "")
    assert by_id["windows_sandbox_cli"].commands == ('Enable-WindowsOptionalFeature -FeatureName "Containers-DisposableClientVM" -All -Online',)
    assert by_id["windows_sandbox_service"].status == "not_applicable"
    assert by_id["windows_sandbox_service"].code == "windows.dependency_unavailable"
    assert by_id["windows_sandbox_slot"].status == "not_applicable"
    assert by_id["windows_sandbox_runtime"].status == "unavailable"
    ready, _, _ = service.check_target_availability(settings, missing_facts, sandbox="wsb")
    assert ready is False

    # WindowsSandbox.exe present on Windows 11 24H2+ (build >= 26100): enabled but not yet initialized.
    legacy_sandbox_exe = fake_windir / "System32" / "WindowsSandbox.exe"
    legacy_sandbox_exe.write_bytes(b"legacy-wsb")
    monkeypatch.setattr("fsq_agent.environments.providers._windows._windows_build_number", lambda: 26100)
    uninit_facts = service.check_prerequisites(settings, sandbox="wsb")
    uninit_by_id = {f.identifier: f for f in uninit_facts}
    assert uninit_by_id["windows_sandbox_cli"].status == "unavailable"
    assert uninit_by_id["windows_sandbox_cli"].code == "windows.sandbox_not_initialized"
    assert "not yet initialized" in uninit_by_id["windows_sandbox_cli"].message.lower()
    assert "WindowsSandbox.exe" in (uninit_by_id["windows_sandbox_cli"].action or "")
    assert "close" in (uninit_by_id["windows_sandbox_cli"].action or "").lower()
    assert uninit_by_id["windows_sandbox_cli"].commands == ("WindowsSandbox.exe",)
    assert uninit_by_id["windows_sandbox_service"].status == "not_applicable"
    assert uninit_by_id["windows_sandbox_slot"].status == "not_applicable"
    ready_uninit, _, _ = service.check_target_availability(settings, uninit_facts, sandbox="wsb")
    assert ready_uninit is False

    # WindowsSandbox.exe present on pre-24H2 host (build < 26100): legacy Windows Sandbox without CLI.
    monkeypatch.setattr("fsq_agent.environments.providers._windows._windows_build_number", lambda: 22631)
    legacy_facts = service.check_prerequisites(settings, sandbox="wsb")
    legacy_by_id = {f.identifier: f for f in legacy_facts}
    assert legacy_by_id["windows_sandbox_cli"].status == "unavailable"
    assert legacy_by_id["windows_sandbox_cli"].code == "windows.sandbox_legacy_without_cli"
    assert "wsb.exe" in legacy_by_id["windows_sandbox_cli"].message
    assert "24H2" in (legacy_by_id["windows_sandbox_cli"].action or "")
    assert legacy_by_id["windows_sandbox_cli"].commands == ()
    assert legacy_by_id["windows_sandbox_service"].status == "not_applicable"
    assert legacy_by_id["windows_sandbox_slot"].status == "not_applicable"
    ready_legacy, _, _ = service.check_target_availability(settings, legacy_facts, sandbox="wsb")
    assert ready_legacy is False
    wsb_path = fake_windir / "System32" / "wsb.exe"
    wsb_path.write_bytes(b"wsb")
    for dll_name in ("mfc140u.dll", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        (fake_windir / "System32" / dll_name).write_bytes(b"dll")
    py_base = tmp_path / "pybase"
    py_base.mkdir()
    (py_base / "python.exe").write_bytes(b"py")
    site_pkg = tmp_path / "site-packages"
    site_pkg.mkdir()
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.base_prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.site.getsitepackages", lambda: [str(site_pkg)])
    monkeypatch.setattr(
        "fsq_agent.environments.providers._windows.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout='{"WindowsSandboxEnvironments": [{"Id": "active-1"}]}', stderr=""),
    )

    busy_facts = service.check_prerequisites(settings, sandbox="wsb")
    busy_by_id = {f.identifier: f for f in busy_facts}
    assert busy_by_id["windows_sandbox_cli"].status == "ready"
    assert busy_by_id["windows_sandbox_service"].status == "ready"
    assert busy_by_id["windows_sandbox_slot"].status == "unavailable"
    assert busy_by_id["windows_sandbox_slot"].code == "windows.sandbox_busy"
    assert busy_by_id["windows_sandbox_runtime"].status == "ready"
    ready_busy, msg_busy, _ = service.check_target_availability(settings, busy_facts, sandbox="wsb")
    assert ready_busy is False
    assert "already running" in msg_busy


def test_resolve_wsb_executable_distinguishes_not_enabled_uninitialized_and_legacy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _resolve_wsb_executable

    fake_windir = tmp_path / "WinCheck"
    sys32 = fake_windir / "System32"
    sys32.mkdir(parents=True)
    fake_localappdata = tmp_path / "LocalAppData"
    fake_localappdata.mkdir()
    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_localappdata))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.shutil.which", lambda _name: None)

    with pytest.raises(ApplicationError) as missing_exc:
        _resolve_wsb_executable()
    assert missing_exc.value.code.value == "environment.unavailable"
    assert missing_exc.value.category.value == "unavailable"
    assert missing_exc.value.details.get("reason") == "windows_sandbox_not_enabled"
    assert missing_exc.value.details.get("stage") == "wsb_cli"
    assert "not installed or not enabled" in missing_exc.value.message
    assert 'Enable-WindowsOptionalFeature -FeatureName "Containers-DisposableClientVM" -All -Online' in (missing_exc.value.action or "")
    assert "nested virtualization" in (missing_exc.value.action or "").lower()
    assert "24H2" in (missing_exc.value.action or "")
    assert "launch Windows Sandbox once" in (missing_exc.value.action or "")

    # WindowsSandbox.exe found in System32 on Windows 11 24H2+ (build >= 26100) while wsb.exe is absent.
    legacy_exe = sys32 / "WindowsSandbox.exe"
    legacy_exe.write_bytes(b"legacy")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._windows_build_number", lambda: 26300)
    with pytest.raises(ApplicationError) as uninit_exc:
        _resolve_wsb_executable()
    assert uninit_exc.value.code.value == "environment.unavailable"
    assert uninit_exc.value.category.value == "unavailable"
    assert uninit_exc.value.details.get("reason") == "windows_sandbox_not_initialized"
    assert uninit_exc.value.details.get("stage") == "wsb_cli"
    assert "not yet initialized" in uninit_exc.value.message.lower()
    assert "WindowsSandbox.exe" in (uninit_exc.value.action or "")

    # CLI quick-test run --sandbox wsb surfaces exit code 4 and windows_sandbox_not_initialized in JSON error envelope.
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "win32")
    uninit_cli_res = CliRunner().invoke(
        main,
        ["--output", "json", "--non-interactive", "quick-test", "run", "--platform", "windows", "--sandbox", "wsb", "--goal", "Open Notepad"],
    )
    assert uninit_cli_res.exit_code == 4, uninit_cli_res.output
    uninit_cli_err = json.loads(uninit_cli_res.output)
    assert uninit_cli_err["type"] == "error"
    assert uninit_cli_err["error"]["code"] == "environment.unavailable"
    assert uninit_cli_err["error"]["details"]["reason"] == "windows_sandbox_not_initialized"

    # Legacy WindowsSandbox.exe found in System32 on pre-24H2 host (build < 26100) while wsb.exe is absent.
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._windows_build_number", lambda: 22631)
    with pytest.raises(ApplicationError) as legacy_exc:
        _resolve_wsb_executable()
    assert legacy_exc.value.code.value == "environment.unavailable"
    assert legacy_exc.value.category.value == "unavailable"
    assert legacy_exc.value.details.get("reason") == "legacy_windows_sandbox_without_cli"
    assert legacy_exc.value.details.get("stage") == "wsb_cli"
    assert "legacy" in legacy_exc.value.message.lower() or "WindowsSandbox.exe" in legacy_exc.value.message
    assert "24H2" in (legacy_exc.value.action or "")

    # Legacy WindowsSandbox.exe discovered via PATH when absent from System32.
    legacy_exe.unlink()
    path_legacy = tmp_path / "PathDir" / "WindowsSandbox.exe"
    path_legacy.parent.mkdir(parents=True)
    path_legacy.write_bytes(b"legacy-path")
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._windows_sandbox.shutil.which",
        lambda name: str(path_legacy) if name.casefold() in {"windowssandbox.exe", "windowssandbox"} else None,
    )
    with pytest.raises(ApplicationError) as path_legacy_exc:
        _resolve_wsb_executable()
    assert path_legacy_exc.value.details.get("reason") == "legacy_windows_sandbox_without_cli"

    # CLI quick-test run --sandbox wsb surfaces exit code 4 and details in JSON error envelope.
    cli_res = CliRunner().invoke(
        main,
        ["--output", "json", "--non-interactive", "quick-test", "run", "--platform", "windows", "--sandbox", "wsb", "--goal", "Open Notepad"],
    )
    assert cli_res.exit_code == 4, cli_res.output
    cli_err = json.loads(cli_res.output)
    assert cli_err["type"] == "error"
    assert cli_err["error"]["code"] == "environment.unavailable"
    assert cli_err["error"]["details"]["reason"] == "legacy_windows_sandbox_without_cli"

    # wsb.exe resolved from %LOCALAPPDATA%\Microsoft\WindowsApps even when missing from PATH and System32.
    windows_apps_wsb = fake_localappdata / "Microsoft" / "WindowsApps" / "wsb.exe"
    windows_apps_wsb.parent.mkdir(parents=True)
    windows_apps_wsb.write_bytes(b"wsb-store-alias")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.shutil.which", lambda _name: None)
    assert _resolve_wsb_executable() == windows_apps_wsb.resolve()


def test_windows_sandbox_prerequisites_resolves_windowsapps_wsb_and_retries_cold_start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.config import Settings
    from fsq_agent.environments import PlatformRuntimeService

    fake_windir = tmp_path / "WinAppsCheck"
    (fake_windir / "System32").mkdir(parents=True)
    for dll_name in ("mfc140u.dll", "msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        (fake_windir / "System32" / dll_name).write_bytes(b"dll")
    fake_localappdata = tmp_path / "LocalAppData"
    windows_apps_wsb = fake_localappdata / "Microsoft" / "WindowsApps" / "wsb.exe"
    windows_apps_wsb.parent.mkdir(parents=True)
    windows_apps_wsb.write_bytes(b"wsb-store-alias")
    py_base = tmp_path / "pybase"
    py_base.mkdir()
    (py_base / "python.exe").write_bytes(b"py")
    site_pkg = tmp_path / "site-packages"
    site_pkg.mkdir()

    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_localappdata))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.environments.providers._windows.shutil.which", lambda _name: None)
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.base_prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.site.getsitepackages", lambda: [str(site_pkg)])
    monkeypatch.setattr("fsq_agent.environments.providers._windows.time.sleep", lambda _s: None)

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient cold start")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")

    monkeypatch.setattr("fsq_agent.environments.providers._windows.subprocess.run", fake_run)

    service = PlatformRuntimeService()
    facts = service.check_prerequisites(Settings(harness={"platform": "windows"}), sandbox="wsb")
    by_id = {f.identifier: f for f in facts}
    assert by_id["windows_sandbox_cli"].status == "ready"
    assert by_id["windows_sandbox_service"].status == "ready"
    assert by_id["windows_sandbox_slot"].status == "ready"
    assert by_id["windows_sandbox_runtime"].status == "ready"
    assert calls == [
        [str(windows_apps_wsb.resolve()), "list", "--raw"],
        [str(windows_apps_wsb.resolve()), "list", "--raw"],
    ]


def test_cli_quick_test_context_sandbox_gates_can_start_and_preserves_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.models import PlatformPrerequisiteCheck, PlatformRuntimeCheck
    from fsq_agent.providers import ProviderReadiness

    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check",
        lambda _self, platform: PlatformRuntimeCheck(platform=platform, status="ready", ready=True, message="ready"),
    )
    monkeypatch.setattr(
        "fsq_agent.application.doctor.check_provider_readiness",
        lambda _settings: ProviderReadiness(ready=True, session_status="session_available", code="provider_session_available", message="ready", action=""),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.check_case_suggestion_readiness", lambda _settings: (True, "ready", ""))

    seen_sandbox_flags: list[str | None] = []

    def fake_prereqs(_self, _settings, *, application_pending=False, require_explicit_selection=False, sandbox=None):
        seen_sandbox_flags.append(sandbox)
        if sandbox != "wsb":
            return ()
        return (
            PlatformPrerequisiteCheck(
                identifier="windows_sandbox_cli",
                code="windows.sandbox_cli_missing",
                status="unavailable",
                message="Windows Sandbox CLI (wsb.exe) is unavailable on this host.",
                action="Enable the Windows Sandbox optional feature.",
            ),
        )

    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites", fake_prereqs)

    default_res = CliRunner().invoke(main, ["--output", "json", "quick-test", "context", "--platform", "windows"])
    assert default_res.exit_code == 0, default_res.output
    default_payload = json.loads(default_res.output)["result"]
    assert default_payload["can_start"] is True
    assert seen_sandbox_flags[-1] is None

    sandbox_res = CliRunner().invoke(main, ["--output", "json", "quick-test", "context", "--platform", "windows", "--sandbox", "WSB"])
    assert sandbox_res.exit_code == 4, sandbox_res.output
    sandbox_payload = json.loads(sandbox_res.output)["result"]
    assert sandbox_payload["can_start"] is False
    assert seen_sandbox_flags[-1] == "wsb"
    check_ids = {item["id"]: item["status"] for item in sandbox_payload["checks"]}
    assert check_ids["windows_sandbox_cli"] == "unavailable"

    # Verify dependency-blocked Windows Sandbox prerequisite (`not_applicable` + `windows.dependency_unavailable`)
    # also gates `target_availability`, `preparation`, and `can_start` in Quick Test context mode.
    def fake_dependency_blocked_prereqs(_self, _settings, *, sandbox=None, **_kw):
        if sandbox != "wsb":
            return ()
        return (
            PlatformPrerequisiteCheck(
                identifier="windows_sandbox_service",
                code="windows.dependency_unavailable",
                status="not_applicable",
                message="Check blocked by windows_sandbox_cli.",
                action="Resolve the blocking Windows Sandbox prerequisite first.",
            ),
        )

    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites", fake_dependency_blocked_prereqs)
    blocked_res = CliRunner().invoke(main, ["--output", "json", "quick-test", "context", "--platform", "windows", "--sandbox", "wsb"])
    assert blocked_res.exit_code == 4, blocked_res.output
    blocked_payload = json.loads(blocked_res.output)["result"]
    assert blocked_payload["can_start"] is False
    assert blocked_payload["diagnosis"]["preparation"]["status"] == "unavailable"
    assert blocked_payload["diagnosis"]["checks"]["target_availability"]["status"] == "unavailable"
    assert blocked_payload["diagnosis"]["checks"]["target_availability"]["code"] == "windows.dependency_unavailable"


def test_cli_doctor_sandbox_requires_windows_platform_and_renders_sandbox_labels(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.models import PlatformPrerequisiteCheck, PlatformRuntimeCheck, WorkspacePlatformStatus, WorkspaceRegistryEntry, WorkspaceStatus
    from fsq_agent.providers import ProviderReadiness

    ws_root = tmp_path / "ws"
    ws_root.mkdir()

    def setup_workspace(platforms: list[str]) -> None:
        monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", lambda: [WorkspaceRegistryEntry(name="ws", root_path=ws_root)])
        monkeypatch.setattr(
            "fsq_agent.application.doctor.inspect_registered_workspace",
            lambda _name, **_kw: WorkspaceStatus(
                name="ws",
                root_path=ws_root,
                status="available",
                message="ok",
                platforms=[
                    WorkspacePlatformStatus(
                        platform=p,
                        config_path=ws_root / ".fsq" / "config" / f"config.{p}.yaml",
                        status="available",
                        message="available",
                    )
                    for p in platforms
                ],
            ),
        )

    setup_workspace(["web"])
    with CliRunner().isolated_filesystem(temp_dir=tmp_path):
        monkeypatch.setattr("fsq_agent.adapters.cli._main.Path.cwd", lambda: ws_root)
        no_win = CliRunner().invoke(main, ["--output", "json", "doctor", "--sandbox", "wsb"])
        assert no_win.exit_code == 3, no_win.output
        err = json.loads(no_win.output)
        assert err["type"] == "error"
        assert err["error"]["category"] == "workspace_configuration"
        assert err["error"]["code"] == "configuration.invalid"

    from fsq_agent.config import Settings

    app_exe = tmp_path / "notepad.exe"
    app_exe.write_bytes(b"exe")
    win_settings = Settings(harness={"platform": "windows", "windows": {"app_path": app_exe}})
    web_settings = Settings(harness={"platform": "web", "web": {"channel": "chrome"}})

    setup_workspace(["web", "windows"])
    monkeypatch.setattr("fsq_agent.application.doctor.load_workspace_platform_settings", lambda _r, p: win_settings if p == "windows" else web_settings)
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check",
        lambda _self, platform: PlatformRuntimeCheck(platform=platform, status="ready", ready=True, message="ready"),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_target_configuration", lambda *_a, **_kw: (True, "ready", ""))
    orig_avail = __import__("fsq_agent.environments", fromlist=["PlatformRuntimeService"]).PlatformRuntimeService.check_target_availability
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check_target_availability",
        lambda self, s, prereqs=None, **kw: (True, "ready", "") if s.harness.platform == "web" else orig_avail(self, s, prereqs, **kw),
    )
    monkeypatch.setattr(
        "fsq_agent.application.doctor.check_provider_readiness",
        lambda _s: ProviderReadiness(ready=True, session_status="session_available", code="provider_session_available", message="ready", action=""),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.check_case_suggestion_readiness", lambda _s: (True, "ready", ""))
    monkeypatch.setattr("fsq_agent.application.doctor.check_dynamic_agent_readiness", lambda _s: (True, "ready", ""))
    monkeypatch.setattr("fsq_agent.application.doctor.validate_strict_core_settings", lambda _s: None)
    monkeypatch.setattr("fsq_agent.application.doctor.CapabilityDefinitionFactory.platform_definitions", lambda *_a, **_kw: [])
    monkeypatch.setattr("fsq_agent.application.doctor.CommonPlatformTools.capability_definitions", list)

    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites",
        lambda _self, settings, *, sandbox=None, **_kw: (
            (
                PlatformPrerequisiteCheck(identifier="windows_sandbox_cli", status="ready", message="wsb.exe ready."),
                PlatformPrerequisiteCheck(
                    identifier="windows_sandbox_slot",
                    code="windows.sandbox_busy",
                    status="unavailable",
                    message="Another Windows Sandbox instance is already running.",
                    action="Close the active Windows Sandbox session before retrying.",
                ),
            )
            if settings.harness.platform == "windows" and sandbox == "wsb"
            else ()
        ),
    )

    monkeypatch.setattr("fsq_agent.adapters.cli._main.Path.cwd", lambda: ws_root)
    human_res = CliRunner().invoke(main, ["doctor", "--sandbox", "wsb"])
    assert human_res.exit_code == 0, human_res.output  # web ready + windows unavailable => partial => exit 0
    assert "Windows Sandbox CLI" in human_res.output
    assert "Windows Sandbox slot" in human_res.output
    assert "windows.sandbox_busy" in human_res.output

    setup_workspace(["windows"])
    win_only_res = CliRunner().invoke(main, ["doctor", "--sandbox", "WSB"])
    assert win_only_res.exit_code == 4, win_only_res.output


def test_discover_python_mounts_and_stage_share_split_base_and_user_site_packages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import fsq_agent
    from fsq_agent.adapters.cli._windows_sandbox import (
        _discover_python_mounts,
        _share_sandbox_folders,
        _stage_sandbox_files,
    )

    fake_windir = tmp_path / "WindowsSplit"
    sys32 = fake_windir / "System32"
    sys32.mkdir(parents=True)
    for dll_name in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        (sys32 / dll_name).write_bytes(b"sys-dll")
    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))

    py_base = tmp_path / "Python312"
    base_site = py_base / "Lib" / "site-packages"
    base_site.mkdir(parents=True)
    (py_base / "python.exe").write_bytes(b"py")

    user_site = tmp_path / "Roaming" / "Python" / "Python312" / "site-packages"
    (user_site / "Pythonwin").mkdir(parents=True)
    (user_site / "pywin32_system32").mkdir(parents=True)
    # mfc140u.dll and pywintypes312.dll live in user-site pywin32!
    (user_site / "Pythonwin" / "mfc140u.dll").write_bytes(b"mfc-user")
    (user_site / "pywin32_system32" / "pywintypes312.dll").write_bytes(b"pywin-user")

    fake_fsq_init = base_site / "fsq_agent" / "__init__.py"
    fake_fsq_init.parent.mkdir(parents=True)
    fake_fsq_init.write_text("# stub\n", encoding="utf-8")

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.base_prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.path", [str(base_site), str(user_site)])
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.site.getsitepackages", lambda: [str(py_base), str(base_site)])
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.site.ENABLE_USER_SITE", True)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.site.getusersitepackages", lambda: str(user_site))
    monkeypatch.setattr(fsq_agent, "__file__", str(fake_fsq_init))

    discovered_base, discovered_sites, pkg_root = _discover_python_mounts()
    assert discovered_base == py_base.resolve()
    assert discovered_sites == (base_site.resolve(), user_site.resolve())
    assert pkg_root is None

    staging = tmp_path / "staging"
    staging.mkdir()
    _stage_sandbox_files(
        staging_dir=staging,
        guest_cwd=r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
        guest_cli_args=["--output", "jsonl", "quick-test", "run", "--platform", "windows", "--goal", "Open Edge"],
        include_package_root=False,
        python_base=discovered_base,
        site_packages=discovered_sites,
    )
    assert (staging / "vc_dlls" / "mfc140u.dll").read_bytes() == b"mfc-user"
    assert (staging / "vc_dlls" / "pywintypes312.dll").read_bytes() == b"pywin-user"

    sitecustomize_src = (staging / "py_shim" / "sitecustomize.py").read_text(encoding="utf-8")
    assert r"C:\\fsq_site" in sitecustomize_src
    assert r"C:\\fsq_site_1" in sitecustomize_src
    compile(sitecustomize_src, "sitecustomize.py", "exec")

    user_run_cmd = (staging / "_user_run.cmd").read_text(encoding="ascii")
    assert r"C:\fsq_site" in user_run_cmd
    assert r"C:\fsq_site_1" in user_run_cmd
    assert r"C:\fsq_site_1\pywin32_system32" in user_run_cmd

    shared_mounts: list[tuple[str, str, bool]] = []

    def capture_wsb(_exe: Path, cmd: Sequence[str], **_kw):
        host_dir = cmd[cmd.index("-f") + 1]
        guest_dir = cmd[cmd.index("-s") + 1]
        writable = "--allow-write" in cmd
        shared_mounts.append((host_dir, guest_dir, writable))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._run_wsb_command", capture_wsb)
    _share_sandbox_folders(
        wsb_executable=tmp_path / "wsb.exe",
        sandbox_id="sbx-1",
        staging_dir=staging,
        python_base=discovered_base,
        site_packages=discovered_sites,
        package_root=None,
        snapshot_fsq_dir=tmp_path / "snap",
        host_mount_root=tmp_path / "ws",
        guest_mount_root=r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
    )
    assert (str(base_site.resolve()), r"C:\fsq_site", False) in shared_mounts
    assert (str(user_site.resolve()), r"C:\fsq_site_1", False) in shared_mounts


def test_windows_sandbox_runtime_prerequisite_finds_dlls_in_user_site_packages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.environments.providers._windows import _check_sandbox_runtime

    fake_windir = tmp_path / "WinNoMfc"
    sys32 = fake_windir / "System32"
    sys32.mkdir(parents=True)
    for dll_name in ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        (sys32 / dll_name).write_bytes(b"dll")
    monkeypatch.setenv("SYSTEMROOT", str(fake_windir))
    monkeypatch.setenv("WINDIR", str(fake_windir))

    py_base = tmp_path / "pybase"
    base_site = py_base / "Lib" / "site-packages"
    base_site.mkdir(parents=True)
    (py_base / "python.exe").write_bytes(b"py")

    user_site = tmp_path / "AppData" / "Roaming" / "Python" / "Python312" / "site-packages"
    (user_site / "Pythonwin").mkdir(parents=True)
    (user_site / "Pythonwin" / "mfc140u.dll").write_bytes(b"mfc")

    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.base_prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.prefix", str(py_base))
    monkeypatch.setattr("fsq_agent.environments.providers._windows.sys.path", [str(base_site)])
    monkeypatch.setattr("fsq_agent.environments.providers._windows.site.getsitepackages", lambda: [str(base_site)])
    monkeypatch.setattr("fsq_agent.environments.providers._windows.site.ENABLE_USER_SITE", True)
    monkeypatch.setattr("fsq_agent.environments.providers._windows.site.getusersitepackages", lambda: str(user_site))
    fake_result = type("R", (), {"ready": True, "message": "ok"})()
    fake_provider = type("FakeProvider", (), {"check": staticmethod(lambda: fake_result)})()
    monkeypatch.setattr("fsq_agent.environments.providers._windows.WINDOWS_RUNTIME_PROVIDER", fake_provider)

    fact = _check_sandbox_runtime()
    assert fact.status == "ready"
    assert fact.identifier == "windows_sandbox_runtime"


def test_emit_sandbox_outcome_surfaces_safe_guest_exception_type_without_leaking_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_stderr = (
        "Traceback (most recent call last):\n"
        '  File "C:\\fsq_site\\fsq_agent\\cli\\__main__.py", line 4, in <module>\n'
        "ModuleNotFoundError: No module named 'annotated_types' (host=C:\\Users\\secret_user\\token_xyz)\n"
    )
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *_a, **_kw: SandboxExecutionOutcome(
            exit_code=1,
            terminal_record=None,
            stderr_text=raw_stderr,
        ),
    )
    json_res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Edge", "--sandbox", "wsb"],
    )
    assert json_res.exit_code == 5, json_res.output
    payload = json.loads(json_res.output)
    details = payload["error"]["details"]
    assert details["exception_type"] == "SandboxMissingTerminalRecordError"
    assert details["has_guest_stderr"] is True
    assert details["guest_exception_type"] == "ModuleNotFoundError"
    assert "annotated_types" not in json_res.output
    assert "secret_user" not in json_res.output
    assert "token_xyz" not in json_res.output

    human_res = CliRunner().invoke(
        main,
        ["quick-test", "run", "--platform", "windows", "--goal", "Open Edge", "--sandbox", "wsb"],
    )
    assert human_res.exit_code == 5
    assert "Diagnostic: SandboxMissingTerminalRecordError (ModuleNotFoundError)" in human_res.output
    assert "secret_user" not in human_res.output


def test_emit_sandbox_outcome_normalizes_ntstatus_exit_code_and_preserves_safe_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_stderr = (
        "Traceback (most recent call last):\n"
        '  File "C:\\fsq_site\\fsq_agent\\cli\\__main__.py", line 4, in <module>\n'
        "ModuleNotFoundError: No module named 'annotated_types' (secret=C:\\Users\\alice\\token123)\n"
    )
    # 0xC0000135 STATUS_DLL_NOT_FOUND as signed 32-bit int
    ntstatus_dll_missing = -1073741515
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *_a, **_kw: SandboxExecutionOutcome(
            exit_code=ntstatus_dll_missing,
            terminal_record=None,
            stderr_text=raw_stderr,
        ),
    )
    json_res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Edge", "--sandbox", "wsb"],
    )
    assert json_res.exit_code == 5, json_res.output
    payload = json.loads(json_res.output)
    details = payload["error"]["details"]
    assert details["stage"] == "guest_result"
    assert details["exception_type"] == "SandboxMissingTerminalRecordError"
    assert details["guest_exception_type"] == "ModuleNotFoundError"
    assert details["guest_exit_code"] == ntstatus_dll_missing
    assert details["guest_exit_code_hex"] == "0xC0000135"
    assert details["guest_exit_code_name"] == "STATUS_DLL_NOT_FOUND"
    assert "alice" not in json_res.output
    assert "token123" not in json_res.output

    human_res = CliRunner().invoke(
        main,
        ["quick-test", "run", "--platform", "windows", "--goal", "Open Edge", "--sandbox", "wsb"],
    )
    assert human_res.exit_code == 5
    assert "Code: internal.error (exit 5, internal)" in human_res.output
    assert "Stage: guest_result" in human_res.output
    assert "Guest Exit Code: -1073741515 (0xC0000135, STATUS_DLL_NOT_FOUND)" in human_res.output
    assert "Diagnostic: SandboxMissingTerminalRecordError (ModuleNotFoundError)" in human_res.output
    assert "token123" not in human_res.output


def test_emit_sandbox_outcome_normalizes_non_contract_exit_codes_for_error_and_result_records(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *_a, **_kw: SandboxExecutionOutcome(
            exit_code=3221225477,  # 0xC0000005 STATUS_ACCESS_VIOLATION
            terminal_record={
                "type": "error",
                "error": {
                    "code": "environment.unavailable",
                    "category": "unavailable",
                    "message": "Sandbox desktop unavailable.",
                },
            },
            stderr_text="",
        ),
    )
    err_res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "wsb"],
    )
    assert err_res.exit_code == 4, err_res.output
    err_payload = json.loads(err_res.output)
    assert err_payload["error"]["details"]["guest_exit_code"] == 3221225477
    assert err_payload["error"]["details"]["guest_exit_code_hex"] == "0xC0000005"
    assert err_payload["error"]["details"]["guest_exit_code_name"] == "STATUS_ACCESS_VIOLATION"

    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *_a, **_kw: SandboxExecutionOutcome(
            exit_code=42,
            terminal_record={
                "type": "result",
                "status": "failed",
                "result": {"status": "failed", "summary": "Assertion failed."},
            },
            stderr_text="",
        ),
    )
    res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "wsb"],
    )
    assert res.exit_code == 1, res.output


def test_wsb_command_and_guest_exec_termination_record_windows_exit_codes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import _run_wsb_command, _stream_and_collect_guest_result

    fake_wsb = tmp_path / "wsb.exe"
    fake_wsb.write_text("stub", encoding="utf-8")
    hresult_access_denied = -2147024891  # 0x80070005 E_ACCESSDENIED
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._windows_sandbox.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, hresult_access_denied, stdout="", stderr="access denied"),
    )
    with pytest.raises(ApplicationError) as wsb_exc:
        _run_wsb_command(fake_wsb, ["start", "--raw"])
    assert wsb_exc.value.details["stage"] == "start"
    assert wsb_exc.value.details["wsb_exit_code"] == hresult_access_denied
    assert wsb_exc.value.details["wsb_exit_code_hex"] == "0x80070005"
    assert wsb_exc.value.details["wsb_exit_code_name"] == "E_ACCESSDENIED"

    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", lambda *_a, **_kw: (_ for _ in ()).throw(wsb_exc.value))
    human_wsb = CliRunner().invoke(
        main,
        ["quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "wsb"],
    )
    assert human_wsb.exit_code == 4
    assert "Code: environment.unavailable (exit 4, unavailable)" in human_wsb.output
    assert "Stage: start" in human_wsb.output
    assert "WSB Exit Code: -2147024891 (0x80070005, E_ACCESSDENIED)" in human_wsb.output

    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "boot_stdout.log").write_text("Traceback (most recent call last):\nImportError: secret path\n", encoding="utf-8")

    class TerminatedProc:
        def poll(self) -> int:
            return -1073741515  # 0xC0000135 STATUS_DLL_NOT_FOUND

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.time.sleep", lambda _s: None)
    with pytest.raises(ApplicationError) as exec_exc:
        _stream_and_collect_guest_result(
            staging_dir=staging,
            exec_proc=TerminatedProc(),  # type: ignore[arg-type]
            host_mount_root=tmp_path,
            guest_mount_root=r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
            event_callback=None,
            timeout_seconds=10.0,
        )
    assert exec_exc.value.details["stage"] == "guest_exec"
    assert exec_exc.value.details["exec_exit_code"] == -1073741515
    assert exec_exc.value.details["exec_exit_code_hex"] == "0xC0000135"
    assert exec_exc.value.details["exec_exit_code_name"] == "STATUS_DLL_NOT_FOUND"
    assert exec_exc.value.details["bootstrap_exception_type"] == "ImportError"

    # F2: non-exception prefix in bootstrap_error.txt is rejected and falls back to validated boot_stdout.log
    (staging / "bootstrap_error.txt").write_text("secret_token_not_exception: details\n", encoding="utf-8")
    with pytest.raises(ApplicationError) as fallback_exc:
        _stream_and_collect_guest_result(
            staging_dir=staging,
            exec_proc=TerminatedProc(),  # type: ignore[arg-type]
            host_mount_root=tmp_path,
            guest_mount_root=r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
            event_callback=None,
            timeout_seconds=10.0,
        )
    assert fallback_exc.value.details["bootstrap_exception_type"] == "ImportError"

    # F4: success result with non-contract guest teardown crash normalizes to INTERNAL (5)
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.execute_in_windows_sandbox",
        lambda *_a, **_kw: SandboxExecutionOutcome(
            exit_code=-1073741819,  # 0xC0000005 STATUS_ACCESS_VIOLATION
            terminal_record={
                "type": "result",
                "status": "success",
                "result": {"status": "success", "summary": "All steps passed."},
            },
            stderr_text="",
        ),
    )
    crash_res = CliRunner().invoke(
        main,
        ["--output", "json", "quick-test", "run", "--platform", "windows", "--goal", "Open Notepad", "--sandbox", "wsb"],
    )
    assert crash_res.exit_code == 5, crash_res.output


def test_wsb_stages_guest_spec_target_options_and_preserves_project_config_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fsq_agent.application.contracts.workspace import QuickTestSandboxSpec

    user_root = tmp_path / "host_user_fsq"
    save_openai_provider(api_key="sk-real-secret-test-key", model="gpt-4.1", user_config_root=user_root)

    case_file = tmp_path / "replay-win.fsq.yaml"
    case_file.write_text(
        "schemaVersion: fsq.ai-test/v1\nname: WinReplay\nplatform: windows\n---\n- waitMs:\n    duration_ms: 10\n",
        encoding="utf-8",
    )
    app_exe = tmp_path / "build" / "custom.exe"
    app_exe.parent.mkdir(parents=True)
    app_exe.write_bytes(b"MZ")

    fake_wsb = tmp_path / "wsb.exe"
    fake_wsb.write_text("stub", encoding="utf-8")
    fake_py_base, fake_site = _create_fake_python_env(tmp_path, monkeypatch)
    wsb_calls: list[list[str]] = []

    def fake_run_wsb(wsb_executable: Path, args: Sequence[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
        wsb_calls.append(list(args))
        if args[0] == "list":
            return subprocess.CompletedProcess(args, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")
        if args[0] == "start":
            return subprocess.CompletedProcess(args, 0, stdout='{"Id": "sandbox-f02-f06"}', stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    setup_exec_cmds: list[list[str]] = []

    def fake_setup_subproc_run(cmd: Sequence[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        setup_exec_cmds.append(list(cmd))
        share_call = next(c for c in wsb_calls if c[0] == "share" and c[c.index("-s") + 1] == r"C:\fsq_sandbox")
        staging = Path(share_call[share_call.index("-f") + 1])
        (staging / "_setup_rc_0.txt").write_text("0\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class DummyProc:
        def poll(self) -> int | None:
            return 0

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    observed_guest_spec: dict[str, object] = {}
    observed_cli_args: list[str] = []

    def fake_popen(args: Sequence[str], **kwargs):
        if "exec" in args and "ExistingLogin" in args:
            share_call = next(c for c in wsb_calls if c[0] == "share" and c[c.index("-s") + 1] == r"C:\fsq_sandbox")
            staging = Path(share_call[share_call.index("-f") + 1])
            guest_spec_file = staging / "_guest_spec.json"
            assert guest_spec_file.is_file()
            observed_guest_spec.update(json.loads(guest_spec_file.read_text(encoding="utf-8")))
            cmd_doc = json.loads((staging / "command.json").read_text(encoding="utf-8"))
            observed_cli_args.extend(cmd_doc["cli_args"])
            (staging / "guest_stdout.jsonl").write_text(
                json.dumps(
                    {
                        "type": "result",
                        "status": "success",
                        "result": {
                            "status": "success",
                            "run_id": "replay-wsb-1",
                            "case_path": rf"C:\fsq_sandbox\case_src\{case_file.name}",
                            "resolved_target": {
                                "platform": "windows",
                                "app_path": r"C:\fsq_app\custom.exe",
                                "source": "cli",
                                "launch_args": ["--flag=1"],
                                "window_title_re": "^Custom.*",
                            },
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            (staging / "exit_code.txt").write_text("0", encoding="utf-8")
            (staging / "done.marker").write_text("done\n", encoding="utf-8")
        return DummyProc()

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._resolve_wsb_executable", lambda: fake_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._discover_python_mounts", lambda: (fake_py_base, fake_site, None))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._run_wsb_command", fake_run_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.run", fake_setup_subproc_run)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._find_sandbox_client_hwnd", lambda: 456)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._send_window_to_bottom_restore_foreground", lambda hwnd, fg: None)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.Popen", fake_popen)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._stop_sandbox_instance", lambda wsb, sid: None)

    outcome = execute_in_windows_sandbox(
        SandboxCommandSpec(
            kind="quick_test_replay",
            current_directory=tmp_path,
            output_format="json",
            non_interactive=True,
            case_path=case_file,
            app="build/custom.exe",
            app_source="project_config",
            launch_args=("--flag=1",),
            window_title_re="^Custom.*",
            sandbox_spec=QuickTestSandboxSpec(backend="wsb", setup=["echo ready"]),
            user_config_root=user_root,
        )
    )
    assert outcome.exit_code == 0
    assert len(setup_exec_cmds) == 1
    setup_cmd = setup_exec_cmds[0]
    assert setup_cmd == [
        str(fake_wsb),
        "exec",
        "--id",
        "sandbox-f02-f06",
        "-r",
        "ExistingLogin",
        "-c",
        r"cmd.exe /d /c C:\fsq_sandbox\_setup_cmd_0.cmd",
        "--raw",
    ]
    assert "-d" not in setup_cmd
    assert observed_guest_spec == {"target": {"launch_args": ["--flag=1"], "window_title_re": "^Custom.*"}}
    assert "--spec" in observed_cli_args
    assert observed_cli_args[observed_cli_args.index("--spec") + 1] == r"C:\fsq_sandbox\_guest_spec.json"
    assert outcome.terminal_record is not None
    resolved_target = outcome.terminal_record["result"]["resolved_target"]
    assert resolved_target["source"] == "project_config"
    assert resolved_target["app_path"] == str(app_exe.resolve())


def test_wsb_prestages_setup_scripts_before_share_without_recreating_on_exec(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import (
        _run_sandbox_setup_commands,
        _write_sandbox_setup_scripts,
    )
    from fsq_agent.application.contracts.workspace import QuickTestSandboxSpec

    unit_staging = tmp_path / "unit_staging"
    unit_staging.mkdir()
    _write_sandbox_setup_scripts(unit_staging, ["echo one", "echo two"])
    assert (unit_staging / "_setup_inner_0.cmd").read_bytes() == b"@echo off\r\necho one\r\n"
    assert (unit_staging / "_setup_inner_1.cmd").read_bytes() == b"@echo off\r\necho two\r\n"
    assert (unit_staging / "_setup_cmd_0.cmd").is_file()
    assert (unit_staging / "_setup_cmd_1.cmd").is_file()

    # Partial staging (missing wrapper) auto-heals when _run_sandbox_setup_commands is called directly
    partial_staging = tmp_path / "partial_staging"
    partial_staging.mkdir()
    (partial_staging / "_setup_inner_0.cmd").write_bytes(b"@echo off\r\necho stale\r\n")
    wsb_stub = tmp_path / "wsb.exe"
    wsb_stub.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._windows_sandbox.subprocess.run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout='{"ExitCode": 0}\n', stderr=""),
    )
    _run_sandbox_setup_commands(
        wsb_stub,
        sandbox_id="sb-partial",
        commands=["echo healed"],
        timeout_seconds=10,
        staging_dir=partial_staging,
    )
    assert (partial_staging / "_setup_inner_0.cmd").read_bytes() == b"@echo off\r\necho healed\r\n"
    assert (partial_staging / "_setup_cmd_0.cmd").is_file()

    # Full execute_in_windows_sandbox flow: scripts exist BEFORE start & share, and are NOT unlinked/rewritten before exec
    user_root = tmp_path / "host_user_fsq"
    save_openai_provider(api_key="sk-real-secret-test-key", model="gpt-4.1", user_config_root=user_root)
    fake_py_base, fake_site = _create_fake_python_env(tmp_path, monkeypatch)

    events_timeline: list[str] = []
    staged_before_share_snapshot: dict[str, bytes] = {}
    post_share_mutations: list[str] = []
    shared_staging_holder: list[Path] = []

    orig_unlink = Path.unlink
    orig_write_bytes = Path.write_bytes

    def spy_unlink(self: Path, *args, **kwargs) -> None:
        if shared_staging_holder and self.parent == shared_staging_holder[0] and self.name.startswith(("_setup_inner_", "_setup_cmd_")):
            post_share_mutations.append(f"unlink:{self.name}")
        return orig_unlink(self, *args, **kwargs)

    def spy_write_bytes(self: Path, data: bytes) -> int:
        if shared_staging_holder and self.parent == shared_staging_holder[0] and self.name.startswith(("_setup_inner_", "_setup_cmd_")):
            post_share_mutations.append(f"write_bytes:{self.name}")
        return orig_write_bytes(self, data)

    monkeypatch.setattr(Path, "unlink", spy_unlink)
    monkeypatch.setattr(Path, "write_bytes", spy_write_bytes)

    def fake_run_wsb(wsb_executable: Path, args: Sequence[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
        verb = args[0]
        if verb == "list":
            return subprocess.CompletedProcess(args, 0, stdout='{"WindowsSandboxEnvironments": []}', stderr="")
        if verb == "start":
            events_timeline.append("start")
            return subprocess.CompletedProcess(args, 0, stdout='{"Id": "sandbox-prestage-1"}', stderr="")
        if verb == "share" and "-s" in args and args[args.index("-s") + 1] == r"C:\fsq_sandbox":
            events_timeline.append("share_staging")
            staging = Path(args[args.index("-f") + 1])
            for name in ("_setup_inner_0.cmd", "_setup_cmd_0.cmd", "_setup_inner_1.cmd", "_setup_cmd_1.cmd"):
                target = staging / name
                assert target.is_file(), f"{name} must be staged before wsb share"
                staged_before_share_snapshot[name] = target.read_bytes()
            shared_staging_holder.append(staging)
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def fake_setup_exec(cmd: Sequence[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        events_timeline.append(f"setup_exec:{cmd[cmd.index('-c') + 1]}")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ExitCode": 0}\n', stderr="")

    class DummyProc:
        def poll(self) -> int | None:
            return 0

        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def fake_popen(args: Sequence[str], **_kwargs):
        if "exec" in args and "ExistingLogin" in args:
            staging = shared_staging_holder[0]
            (staging / "guest_stdout.jsonl").write_text(
                json.dumps({"type": "result", "status": "success", "result": {"status": "success", "run_id": "r-prestage"}}) + "\n",
                encoding="utf-8",
            )
            (staging / "exit_code.txt").write_text("0", encoding="utf-8")
            (staging / "done.marker").write_text("done\n", encoding="utf-8")
        return DummyProc()

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.sys.platform", "win32")
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._resolve_wsb_executable", lambda: wsb_stub)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._discover_python_mounts", lambda: (fake_py_base, fake_site, None))
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._run_wsb_command", fake_run_wsb)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.run", fake_setup_exec)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._find_sandbox_client_hwnd", lambda: 789)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._send_window_to_bottom_restore_foreground", lambda hwnd, fg: None)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.Popen", fake_popen)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox._stop_sandbox_instance", lambda wsb, sid: None)

    outcome = execute_in_windows_sandbox(
        SandboxCommandSpec(
            kind="quick_test_run",
            current_directory=tmp_path,
            output_format="json",
            non_interactive=True,
            goal="Verify prestage",
            sandbox_spec=QuickTestSandboxSpec(backend="wsb", setup=["echo alpha", "echo beta"]),
            user_config_root=user_root,
        )
    )
    assert outcome.exit_code == 0
    assert events_timeline == [
        "start",
        "share_staging",
        r"setup_exec:cmd.exe /d /c C:\fsq_sandbox\_setup_cmd_0.cmd",
        r"setup_exec:cmd.exe /d /c C:\fsq_sandbox\_setup_cmd_1.cmd",
    ]
    assert staged_before_share_snapshot["_setup_inner_0.cmd"] == b"@echo off\r\necho alpha\r\n"
    assert staged_before_share_snapshot["_setup_inner_1.cmd"] == b"@echo off\r\necho beta\r\n"
    assert post_share_mutations == []


def test_wsb_setup_commands_waits_briefly_for_vsmb_stderr_flush_on_nonzero_raw_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from fsq_agent.adapters.cli._windows_sandbox import (
        _run_sandbox_setup_commands,
        _write_sandbox_setup_scripts,
    )

    wsb_stub = tmp_path / "wsb.exe"
    wsb_stub.write_text("stub", encoding="utf-8")

    # 1. Delayed VSMB flush: rc appears on sleep #1, stderr flushes on sleep #2
    staging_delayed = tmp_path / "staging_delayed"
    staging_delayed.mkdir()
    _write_sandbox_setup_scripts(staging_delayed, ["echo guest_setup_failure_marker 1>&2 & exit /b 7"])

    def fake_real_subproc_delayed(cmd: Sequence[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout='{\n  "ExitCode": 7\n}\n', stderr="")

    fake_real_subproc_delayed.__module__ = "subprocess"
    sleep_delays: list[float] = []

    def fake_sleep_delayed(seconds: float) -> None:
        sleep_delays.append(seconds)
        if len(sleep_delays) == 1:
            (staging_delayed / "_setup_stderr_0.log").write_text("", encoding="utf-8")
            (staging_delayed / "_setup_rc_0.txt").write_text("7\n", encoding="utf-8")
        elif len(sleep_delays) == 2:
            (staging_delayed / "_setup_stderr_0.log").write_text(
                "guest_setup_failure_marker api_key=FLUSH_SECRET_321\n",
                encoding="utf-8",
            )

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.run", fake_real_subproc_delayed)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.time.sleep", fake_sleep_delayed)

    with pytest.raises(ApplicationError) as delayed_exc:
        _run_sandbox_setup_commands(
            wsb_stub,
            sandbox_id="sb-vsmb-flush",
            commands=["echo guest_setup_failure_marker 1>&2 & exit /b 7"],
            timeout_seconds=10,
            staging_dir=staging_delayed,
        )
    assert sleep_delays == [0.05, 0.05]
    assert delayed_exc.value.details["stage"] == "sandbox_setup"
    assert delayed_exc.value.details["reason"] == "setup_failed"
    assert delayed_exc.value.details["exit_code"] == 7
    assert "guest_setup_failure_marker" in str(delayed_exc.value.details["stderr_excerpt"])
    assert "FLUSH_SECRET_321" not in str(delayed_exc.value.details["stderr_excerpt"])
    assert "[REDACTED]" in str(delayed_exc.value.details["stderr_excerpt"])

    # 2. Bounded VSMB wait when failing command never writes stderr/rc files (<= 0.5s total)
    staging_empty = tmp_path / "staging_empty"
    staging_empty.mkdir()
    _write_sandbox_setup_scripts(staging_empty, ["exit /b 1"])

    def fake_real_subproc_empty(cmd: Sequence[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout='{\n  "ExitCode": 1\n}\n', stderr="")

    fake_real_subproc_empty.__module__ = "subprocess"
    bounded_sleeps: list[float] = []
    fake_clock = [200.0]

    def fake_monotonic() -> float:
        return fake_clock[0]

    def fake_sleep_bounded(seconds: float) -> None:
        bounded_sleeps.append(seconds)
        fake_clock[0] += seconds

    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.subprocess.run", fake_real_subproc_empty)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.time.monotonic", fake_monotonic)
    monkeypatch.setattr("fsq_agent.adapters.cli._windows_sandbox.time.sleep", fake_sleep_bounded)

    with pytest.raises(ApplicationError) as empty_exc:
        _run_sandbox_setup_commands(
            wsb_stub,
            sandbox_id="sb-vsmb-empty",
            commands=["exit /b 1"],
            timeout_seconds=10,
            staging_dir=staging_empty,
        )
    assert 1 <= len(bounded_sleeps) <= 10
    assert sum(bounded_sleeps) <= 0.5 + 1e-9
    assert empty_exc.value.details["exit_code"] == 1
