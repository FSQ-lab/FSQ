# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from fsq_agent.adapters.cli import main as cli_main
from fsq_agent.adapters.cli._windows_sandbox import (
    SandboxCommandSpec,
    SandboxExecutionOutcome,
    _build_guest_cli_args,
    _run_sandbox_setup_commands,
    render_wsb_config_xml,
    resolve_sandbox_mounts_and_guest_app,
    sanitize_setup_stderr,
    strip_sandbox_paths_from_case_yaml,
)
from fsq_agent.application import (
    ApplicationError,
    ApplicationErrorCategory,
    ApplicationErrorCode,
    QuickTestDiagnosis,
    QuickTestSandboxMount,
    QuickTestSandboxSpec,
    QuickTestSpec,
    QuickTestTargetSpec,
)
from fsq_agent.application._quick_test_diagnosis import build_quick_test_error_diagnosis, build_quick_test_run_diagnosis
from fsq_agent.application.contracts import (
    QuickTestDiagnosis as ContractsQuickTestDiagnosis,
)
from fsq_agent.application.contracts import (
    QuickTestSandboxMount as ContractsQuickTestSandboxMount,
)
from fsq_agent.application.contracts import (
    QuickTestSandboxSpec as ContractsQuickTestSandboxSpec,
)
from fsq_agent.application.contracts import (
    QuickTestSpec as ContractsQuickTestSpec,
)
from fsq_agent.application.contracts import (
    QuickTestTargetSpec as ContractsQuickTestTargetSpec,
)
from fsq_agent.application.workspace import (
    QuickTestDiagnosis as WorkspaceQuickTestDiagnosis,
)
from fsq_agent.application.workspace import (
    QuickTestSandboxMount as WorkspaceQuickTestSandboxMount,
)
from fsq_agent.application.workspace import (
    QuickTestSandboxSpec as WorkspaceQuickTestSandboxSpec,
)
from fsq_agent.application.workspace import (
    QuickTestSpec as WorkspaceQuickTestSpec,
)
from fsq_agent.application.workspace import (
    QuickTestTargetSpec as WorkspaceQuickTestTargetSpec,
)

# ---------------------------------------------------------------------------
# 1. Structured QuickTest contracts & exports
# ---------------------------------------------------------------------------


def test_slice3_contracts_exported_identically_and_forbid_extra_fields(tmp_path: Path) -> None:
    assert QuickTestTargetSpec is ContractsQuickTestTargetSpec is WorkspaceQuickTestTargetSpec
    assert QuickTestSandboxMount is ContractsQuickTestSandboxMount is WorkspaceQuickTestSandboxMount
    assert QuickTestSandboxSpec is ContractsQuickTestSandboxSpec is WorkspaceQuickTestSandboxSpec
    assert QuickTestSpec is ContractsQuickTestSpec is WorkspaceQuickTestSpec
    assert QuickTestDiagnosis is ContractsQuickTestDiagnosis is WorkspaceQuickTestDiagnosis

    spec = QuickTestSpec(
        platform="windows",
        goal="Open Edge Canary and toggle dark mode",
        acceptance_criteria=["Dark theme is active"],
        target=QuickTestTargetSpec(app_id="edge-canary"),
        sandbox=QuickTestSandboxSpec(
            backend="wsb",
            mounts=[QuickTestSandboxMount(host=tmp_path, guest=r"C:\fsq_app", readonly=True)],
            setup=["echo ready"],
            setup_timeout_seconds=60,
        ),
        save_case="settings/dark-mode",
    )
    assert spec.target is not None
    assert spec.target.app_id == "edge-canary"
    assert spec.sandbox is not None
    assert spec.sandbox.setup_timeout_seconds == 60

    with pytest.raises(ValidationError):
        QuickTestSpec.model_validate({"platform": "windows", "goal": "Test", "unknown_field": 123})
    with pytest.raises(ValidationError):
        QuickTestTargetSpec(app_id="edge", app_path="out/msedge.exe")
    with pytest.raises(ValidationError):
        QuickTestSandboxMount(host=tmp_path, guest=r"C:\fsq_app\..\escape")
    with pytest.raises(ValidationError):
        QuickTestSandboxMount(host=tmp_path, guest="relative/path")

    diag = QuickTestDiagnosis(
        stage="sandbox_setup",
        failure_category="environment.unavailable",
        failed_step=None,
        summary="Setup failed",
        key_screenshots=[],
        runtime_errors=[{"exit_code": 1}],
        repro_case_path=None,
        report_path=None,
    )
    assert diag.stage == "sandbox_setup"
    with pytest.raises(ValidationError):
        QuickTestDiagnosis.model_validate({"stage": "invalid_stage", "failure_category": "x", "summary": "y"})


# ---------------------------------------------------------------------------
# 2. CLI --spec <-|file> parsing, stdin JSON/YAML, conflicts, 3-tier precedence
# ---------------------------------------------------------------------------


def test_cli_quick_test_run_spec_stdin_json_and_file_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_requests = []

    async def fake_run(request, **_kwargs):
        seen_requests.append(request)
        return SimpleNamespace(
            status="success",
            model_dump=lambda **_kw: {"status": "success", "run_id": "run-spec-1", "summary": "Passed"},
        )

    monkeypatch.setattr("fsq_agent.adapters.cli._main.run_quick_test", fake_run)
    monkeypatch.chdir(tmp_path)

    # JSON from stdin
    spec_payload = {
        "platform": "windows",
        "goal": "Verify settings",
        "acceptance_criteria": ["Theme switches to dark"],
        "target": {"app_id": "edge-canary"},
        "save_case": "settings/dark-mode",
    }
    runner = CliRunner()
    res = runner.invoke(
        cli_main,
        ["--output", "json", "quick-test", "run", "--spec", "-"],
        input=json.dumps(spec_payload),
    )
    assert res.exit_code == 0, res.output
    assert len(seen_requests) == 1
    assert seen_requests[0].platform == "windows"
    assert seen_requests[0].app == "edge-canary"
    assert seen_requests[0].save_case == "settings/dark-mode"
    assert "Theme switches to dark" in seen_requests[0].goal

    # YAML from file
    yaml_file = tmp_path / "run-spec.yaml"
    yaml_file.write_text(
        "platform: macos\ngoal: Open Calculator\ntarget:\n  app_id: com.apple.Calculator\nsave_case: true\n",
        encoding="utf-8",
    )
    res_yaml = runner.invoke(cli_main, ["--output", "json", "quick-test", "run", "--spec", str(yaml_file)])
    assert res_yaml.exit_code == 0, res_yaml.output
    assert seen_requests[-1].platform == "macos"
    assert seen_requests[-1].app == "com.apple.Calculator"
    assert seen_requests[-1].save_case is True


def test_cli_quick_test_run_spec_conflict_and_unknown_field_rejected_with_diagnosis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    # Unknown field in --spec fails with exit 2 and inline diagnosis
    bad_spec = runner.invoke(
        cli_main,
        ["--output", "json", "quick-test", "run", "--spec", "-"],
        input=json.dumps({"platform": "windows", "goal": "Test", "extra_bogus": True}),
    )
    assert bad_spec.exit_code == 2
    bad_env = json.loads(bad_spec.output)
    assert bad_env["type"] == "error"
    assert bad_env["diagnosis"]["stage"] == "preparation"
    assert bad_env["diagnosis"]["failure_category"] == "case.invalid"

    # Conflicting --platform vs spec.platform fails with exit 2
    conflict_res = runner.invoke(
        cli_main,
        ["--output", "json", "quick-test", "run", "--platform", "macos", "--spec", "-"],
        input=json.dumps({"platform": "windows", "goal": "Test"}),
    )
    assert conflict_res.exit_code == 2
    conflict_env = json.loads(conflict_res.output)
    assert conflict_env["type"] == "error"
    assert "Conflicting" in conflict_env["error"]["message"]
    assert conflict_env["diagnosis"]["stage"] == "preparation"


def test_cli_quick_test_replay_spec_stdin_and_platform_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case_path = tmp_path / "sample.fsq.yaml"
    case_path.write_text(
        "schemaVersion: fsq.ai-test/v1\nname: Sample\nplatform: macos\nappId: com.apple.Calculator\n---\n- waitMs: 50\n",
        encoding="utf-8",
    )
    seen_requests = []
    monkeypatch.setattr(
        "fsq_agent.adapters.cli._main.replay_quick_test",
        lambda req: (
            seen_requests.append(req)
            or SimpleNamespace(
                status="failed",
                model_dump=lambda **_kw: {
                    "status": "failed",
                    "run_id": "replay-fail-1",
                    "case_path": str(case_path),
                    "summary": "Assertion failed on step 1",
                    "warnings": [],
                },
            )
        ),
    )
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()

    res = runner.invoke(
        cli_main,
        ["--output", "json", "quick-test", "replay", str(case_path), "--spec", "-"],
        input=json.dumps({"platform": "macos", "target": {"app_id": "com.apple.Notes"}}),
    )
    assert res.exit_code == 1
    assert seen_requests[-1].app == "com.apple.Notes"
    env = json.loads(res.output)
    assert env["type"] == "result"
    assert env["result"]["diagnosis"]["stage"] == "execution"
    assert env["result"]["diagnosis"]["repro_case_path"] == str(case_path)

    # Platform mismatch rejected with exit 2
    mismatch = runner.invoke(
        cli_main,
        ["--output", "json", "quick-test", "replay", str(case_path), "--spec", "-"],
        input=json.dumps({"platform": "windows"}),
    )
    assert mismatch.exit_code == 2
    mismatch_env = json.loads(mismatch.output)
    assert mismatch_env["diagnosis"]["stage"] == "preparation"


# ---------------------------------------------------------------------------
# 3. Diagnosis sanitization & stage attribution
# ---------------------------------------------------------------------------


def test_diagnosis_sanitizes_secrets_and_attributes_stages(tmp_path: Path) -> None:
    exec_result = tmp_path / "execution-result.json"
    exec_result.write_text(
        json.dumps(
            {
                "steps": [
                    {"index": 0, "status": "passed", "action": "launch"},
                    {"index": 1, "status": "failed", "action": "click", "error": "Boom api_key=SUPER_SECRET_TOKEN"},
                ]
            }
        ),
        encoding="utf-8",
    )
    manifest = tmp_path / "evidence-manifest.json"
    manifest.write_text(
        json.dumps({"artifacts": [{"kind": "screenshot", "relative_path": "shots/step1.png"}]}),
        encoding="utf-8",
    )

    diag = build_quick_test_run_diagnosis(
        status="failed",
        summary="Failed with SUPER_SECRET_TOKEN in message",
        execution_result_path=exec_result,
        evidence_manifest_path=manifest,
        report_path=tmp_path / "report.html",
        secrets=("SUPER_SECRET_TOKEN",),
    )
    assert diag is not None
    assert diag.stage == "execution"
    assert diag.failed_step == 1
    assert "SUPER_SECRET_TOKEN" not in diag.summary
    assert "SUPER_SECRET_TOKEN" not in json.dumps(diag.runtime_errors)
    assert len(diag.key_screenshots) == 1

    # Passing run with save_case conflict -> stage == "save_case"
    save_diag = build_quick_test_run_diagnosis(
        status="success",
        summary="Passed",
        save_case_outcome="conflict",
        warnings=["case.publication_conflict"],
    )
    assert save_diag is not None
    assert save_diag.stage == "save_case"
    assert save_diag.failure_category == "save_case.conflict"

    # Passing run without save error -> None
    assert build_quick_test_run_diagnosis(status="success", summary="All good") is None

    # Sandbox setup error -> stage == "sandbox_setup"
    setup_err = ApplicationError(
        code=ApplicationErrorCode.ENVIRONMENT_UNAVAILABLE,
        category=ApplicationErrorCategory.UNAVAILABLE,
        message="Windows Sandbox setup command #1 failed",
        details={"stage": "sandbox_setup", "exit_code": 7, "stderr_excerpt": "fatal"},
    )
    err_diag = build_quick_test_error_diagnosis(setup_err)
    assert err_diag.stage == "sandbox_setup"
    assert err_diag.runtime_errors[0]["exit_code"] == 7


# ---------------------------------------------------------------------------
# 4. Windows Sandbox: mounts XML, auto .exe mount/rebase, setup timeout/fail,
#    quick_test_replay guest args, and host-side --save promotion gate
# ---------------------------------------------------------------------------


def test_wsb_mounts_xml_and_auto_local_exe_readonly_mount(tmp_path: Path) -> None:
    app_dir = tmp_path / "out" / "Default"
    app_dir.mkdir(parents=True)
    exe_path = app_dir / "msedge.exe"
    exe_path.write_bytes(b"MZ")

    # Auto-mount when sandbox.mounts is omitted
    mounts, guest_app, rebases = resolve_sandbox_mounts_and_guest_app(
        app="out/Default/msedge.exe",
        current_directory=tmp_path,
        sandbox_spec=QuickTestSandboxSpec(backend="wsb"),
    )
    assert len(mounts) == 1
    assert mounts[0].host == app_dir.resolve()
    assert mounts[0].guest == r"C:\fsq_app"
    assert mounts[0].readonly is True
    assert guest_app == r"C:\fsq_app\msedge.exe"
    assert rebases == [(r"C:\fsq_app", app_dir.resolve())]

    xml = render_wsb_config_xml(mounts)
    assert "<MappedFolders>" in xml
    assert "<SandboxFolder>C:\\fsq_app</SandboxFolder>" in xml
    assert "<ReadOnly>true</ReadOnly>" in xml

    # Explicit mount covering exe rebases under custom guest path
    explicit_mounts, explicit_guest_app, _ = resolve_sandbox_mounts_and_guest_app(
        app="out/Default/msedge.exe",
        current_directory=tmp_path,
        sandbox_spec=QuickTestSandboxSpec(
            backend="wsb",
            mounts=[QuickTestSandboxMount(host=tmp_path / "out", guest=r"C:\custom_build", readonly=False)],
        ),
    )
    assert len(explicit_mounts) == 1
    assert explicit_guest_app == r"C:\custom_build\Default\msedge.exe"
    assert "<ReadOnly>false</ReadOnly>" in render_wsb_config_xml(explicit_mounts)


def test_wsb_setup_commands_failure_and_timeout_attribute_sandbox_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wsb_exe = tmp_path / "wsb.exe"
    wsb_exe.write_bytes(b"")

    # Non-zero exit code with secret in stderr
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[],
            returncode=42,
            stdout="",
            stderr="Install failed: api_key=LEAKED_SECRET_123",
        ),
    )
    with pytest.raises(ApplicationError) as fail_exc:
        _run_sandbox_setup_commands(wsb_exe, sandbox_id="sb-1", commands=["installer.exe /S"], timeout_seconds=30)
    assert fail_exc.value.details["stage"] == "sandbox_setup"
    assert fail_exc.value.details["exit_code"] == 42
    assert "LEAKED_SECRET_123" not in str(fail_exc.value.details["stderr_excerpt"])
    assert "[REDACTED]" in str(fail_exc.value.details["stderr_excerpt"])

    # Timeout
    def raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd="wsb", timeout=1, stderr=b"stuck token=SECRET_XYZ")

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(ApplicationError) as timeout_exc:
        _run_sandbox_setup_commands(wsb_exe, sandbox_id="sb-1", commands=["hang.cmd"], timeout_seconds=1)
    assert timeout_exc.value.details["stage"] == "sandbox_setup"
    assert timeout_exc.value.details["reason"] == "setup_timeout"
    assert "SECRET_XYZ" not in str(timeout_exc.value.details["stderr_excerpt"])
    assert "SECRET_XYZ" not in sanitize_setup_stderr("token=SECRET_XYZ")


def test_wsb_quick_test_replay_guest_args_and_strip_sandbox_paths(tmp_path: Path) -> None:
    case_path = tmp_path / "win.fsq.yaml"
    case_path.write_text(
        "schemaVersion: fsq.ai-test/v1\nname: Win\nplatform: windows\n---\n- waitMs: 50\n",
        encoding="utf-8",
    )
    spec = SandboxCommandSpec(
        kind="quick_test_replay",
        current_directory=tmp_path,
        output_format="json",
        non_interactive=True,
        case_path=case_path,
        app="out/msedge.exe",
    )
    external_case, args = _build_guest_cli_args(
        spec,
        host_mount_root=tmp_path / "qt-root",
        guest_mount_root=r"C:\Users\WDAGUtilityAccount\.fsq\quick-test",
        guest_app=r"C:\fsq_app\msedge.exe",
    )
    assert external_case == case_path.resolve()
    assert "quick-test" in args
    assert "replay" in args
    assert "--app" in args
    assert args[args.index("--app") + 1] == r"C:\fsq_app\msedge.exe"

    # Strip sandbox paths from recorded YAML before host promotion
    raw_yaml = "schemaVersion: fsq.ai-test/v1\nname: Win\nplatform: windows\nappId: C:\\fsq_app\\msedge.exe\n---\n- waitMs: 50\n"
    cleaned = strip_sandbox_paths_from_case_yaml(raw_yaml)
    header = next(yaml.safe_load_all(cleaned))
    assert "appId" not in header


def test_wsb_quick_test_run_with_app_and_save_promotes_on_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded_bytes = b"schemaVersion: fsq.ai-test/v1\nname: Dark Mode\ndescription: Toggle dark mode\nplatform: windows\n---\n- waitMs:\n    duration_ms: 100\n"
    captured_specs: list[SandboxCommandSpec] = []

    def fake_wsb(spec: SandboxCommandSpec, **_kw) -> SandboxExecutionOutcome:
        captured_specs.append(spec)
        return SandboxExecutionOutcome(
            exit_code=0,
            terminal_record={
                "type": "result",
                "status": "success",
                "result": {
                    "status": "success",
                    "run_id": "wsb-run-save-1",
                    "summary": "Dark mode enabled",
                    "recording_draft": False,
                    "warnings": [],
                },
            },
            stderr_text="",
            recovered_candidate_bytes=recorded_bytes,
        )

    monkeypatch.setattr("fsq_agent.adapters.cli._main.execute_in_windows_sandbox", fake_wsb)
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    res = runner.invoke(
        cli_main,
        [
            "--output",
            "json",
            "quick-test",
            "run",
            "--platform",
            "windows",
            "--app",
            "edge-canary",
            "--sandbox",
            "wsb",
            "--goal",
            "Enable dark mode",
            "--save",
            "settings/dark-mode",
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured_specs[0].app == "edge-canary"
    assert captured_specs[0].save_case == "settings/dark-mode"
    env = json.loads(res.output)
    saved_path = tmp_path / "fsq-tests" / "windows" / "settings" / "dark-mode.fsq.yaml"
    assert saved_path.is_file()
    assert env["result"]["save_case_outcome"] == "created"
    assert Path(env["result"]["saved_case_path"]) == saved_path.resolve()


# ---------------------------------------------------------------------------
# 5. Bundled SKILL.md reflects Slice 3 unified CLI, --spec, WSB, diagnosis
# ---------------------------------------------------------------------------


def test_bundled_skill_documents_slice3_capabilities() -> None:
    skill_text = (Path(__file__).resolve().parents[1] / "fsq_agent" / "resources" / "skills" / "fsq" / "SKILL.md").read_text(encoding="utf-8")
    for token in (
        "quick-test replay",
        "--app",
        "--save",
        "--spec -",
        "--sandbox wsb",
        "diagnosis",
        "sandbox_setup",
        r"C:\fsq_app",
    ):
        assert token in skill_text, f"Missing {token!r} in SKILL.md"
