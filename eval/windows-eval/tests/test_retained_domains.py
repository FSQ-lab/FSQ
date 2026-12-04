# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import goal_context
import guest_runner as guest
import session_reset as reset
from waa_eval import sha256


@pytest.fixture
def installed_app(tmp_path, monkeypatch):
    monkeypatch.setattr(reset, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Programs"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "x86"))
    monkeypatch.setenv("PYTHONPATH", "")
    executable = tmp_path / "Windows" / "ImmersiveControlPanel" / "SystemSettings.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"installed settings")
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetFileVersionInfo=lambda *args: {"FileVersionMS": 1 << 16, "FileVersionLS": 2 << 16}))
    return executable


def test_settings_live_executable_and_version_are_not_domain_gated(installed_app):
    assert reset.retained_program_files("settings") == [installed_app]
    evidence = guest.retained_application("settings")
    assert evidence["version"] == "1.0.2.0"
    assert evidence["executable"] == str(installed_app)
    assert evidence["exe_sha256"] == sha256(installed_app)


@pytest.mark.parametrize("domain", ["", "../settings", "settings\\other", "x\0", None])
def test_retained_still_rejects_unsafe_domain_components(domain):
    with pytest.raises(reset.ResetFailure, match="invalid_execution_domain"):
        reset.require_execution_support(domain, retained=True)


def test_unmapped_retained_application_context_preserves_original_task():
    config = {"instruction": "Original task, unchanged.", "related_apps": ["future_application"]}
    context = goal_context.build_goal_context(config, retained=True)
    assert context["target_application"] == "future application"
    assert context["original_instruction"] == config["instruction"]
    assert context["submitted_goal"] == "Target application: future application.\n\nOriginal task, unchanged."
    with pytest.raises(ValueError, match="no explicit supported mapping"):
        goal_context.build_goal_context(config)


def test_missing_settings_is_explicit_not_a_domain_rejection(installed_app):
    installed_app.unlink()
    with pytest.raises(reset.ResetFailure, match="retained_application_program_file_missing"):
        reset.retained_program_files("settings")


def test_generic_installed_application_uses_public_inventory(installed_app, monkeypatch):
    candidate = SimpleNamespace(label="Future Application", aliases=(), app_path=installed_app)
    inventory = SimpleNamespace(status="complete", candidates=[candidate], code=None)
    monkeypatch.setitem(sys.modules, "fsq_agent.config", SimpleNamespace(load_windows_application_catalogue=lambda: ()))
    monkeypatch.setitem(sys.modules, "fsq_agent.environments", SimpleNamespace(PlatformRuntimeService=lambda: SimpleNamespace(list_applications=lambda **kwargs: inventory)))
    assert reset.retained_program_files("future_application") == [installed_app]
    inventory.candidates = [candidate, SimpleNamespace(label=candidate.label, aliases=(), app_path=installed_app.parent / "other.exe")]
    with pytest.raises(reset.ResetFailure, match="retained_application_identity_ambiguous"):
        reset.retained_program_files("future_application")
    inventory.candidates = []
    with pytest.raises(reset.ResetFailure, match="retained_application_not_found"):
        reset.retained_program_files("future_application")
    inventory.status = "error"
    with pytest.raises(reset.ResetFailure, match="retained_application_discovery_failed"):
        reset.retained_program_files("future_application")


def test_generic_retained_validation_keeps_source_identity(tmp_path, monkeypatch):
    path = tmp_path / "examples" / "vs_code" / "one.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id": "one", "related_apps": ["vscode"]}))
    monkeypatch.setattr(guest, "CASES", tmp_path)
    entry = {"case_id": "one", "case_relative": str(path.relative_to(tmp_path)), "case_sha256": sha256(path)}
    assert guest.validate_case_entry(entry, "vs_code", retained=True)["related_apps"] == ["vscode"]
    path.write_text(json.dumps({"id": "one", "related_apps": ["settings"]}))
    with pytest.raises(ValueError, match="identity mismatch"):
        guest.validate_case_entry(entry, "vs_code", retained=True)
    entry["case_sha256"] = sha256(path)
    with pytest.raises(reset.ResetFailure):
        guest.validate_case_entry(entry, "vs_code", retained=True)


def test_generic_owner_preserves_existing_apps_and_only_closes_fresh_verified_pids(installed_app, monkeypatch):
    active = []
    stopped = []

    def process(pid, image, created):
        def terminate():
            stopped.append(pid)
            active.remove(item)

        item = SimpleNamespace(
            pid=pid,
            name=lambda: Path(image).name,
            exe=lambda: str(image),
            create_time=lambda: created,
            username=lambda: "WDAGUtilityAccount",
            terminate=terminate,
            wait=lambda **kwargs: None,
        )
        return item

    controller = SimpleNamespace(pid=99, parents=lambda: [], create_time=lambda: 90)
    fake = SimpleNamespace(
        Process=lambda pid=None: controller if pid is None else next(p for p in active if p.pid == pid),
        process_iter=lambda: list(active),
        NoSuchProcess=ProcessLookupError,
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)
    monkeypatch.setattr(reset.time, "time", lambda: 100)
    monkeypatch.setattr(reset.os, "getpid", lambda: 99)
    stop_verified = reset.stop_verified
    monkeypatch.setattr(reset, "stop_verified", lambda record, factory: stop_verified(record, factory, guard=lambda: None))
    active.append(process(1, installed_app, 50))
    owner = reset.GuestProcesses("settings")
    assert owner.records() == []
    active.append(process(2, installed_app, 101))
    assert [row["pid"] for row in owner.close()] == [2]
    assert stopped == [2]
    assert active[0].pid == 1
    active.append(process(3, installed_app.parent / "untrusted" / installed_app.name, 102))
    with pytest.raises(reset.ResetFailure, match="guest_process_image_unverified"):
        owner.close()
    assert stopped == [2]


def test_cleanup_reports_preserved_apps_without_weakening_controller_completion():
    existing = {"pid": 7, "created": 50, "image": "verified.exe"}
    result = {}
    guest.close_case_processes(result, SimpleNamespace(close=lambda: [], preserved_applications={7: existing}))
    assert result["application_cleanup"] == "closed_verified_app_and_helpers"
    assert result["application_cleanup_scope"] == "new_owned_apps_and_helpers"
    assert result["preserved_preexisting_apps"] == [existing]
    assert result["debug_state_preserved"] is True


def test_retained_host_admission_reaches_attach_for_settings(tmp_path, monkeypatch):
    import retained_case

    def attach(sandbox_id):
        assert sandbox_id == "selected"
        raise RuntimeError("reached_attach_without_domain_gate")

    monkeypatch.setattr(retained_case.SandboxSession, "attach", attach)
    with pytest.raises(RuntimeError, match="reached_attach_without_domain_gate"):
        retained_case.execute_retained_case(SimpleNamespace(retained_sandbox_id="selected"), SimpleNamespace(domain="settings"), {}, tmp_path)


@pytest.mark.parametrize("domain", ["settings", "clock", "file_explorer", "vlc", "vs_code", "libreoffice_writer", "future_application"])
def test_all_retained_domains_reach_capability_execution(tmp_path, monkeypatch, domain):
    home = tmp_path / "home"
    home.mkdir()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    calls = []
    monkeypatch.setattr(guest, "require_guest", lambda: None)
    monkeypatch.setattr(guest, "HOME", home)
    monkeypatch.setattr(guest, "configure_runtime", lambda spec: None)
    monkeypatch.setattr(guest, "validate_case_entry", lambda *args, **kwargs: {})
    owner = SimpleNamespace(close=lambda: [])

    def run_case(spec, *, retained):
        calls.append((spec["domain"], retained))
        return {"status": "scored", "score": 1}

    result = guest.run_retained_case(
        {"domain": domain, "case_id": "one", "case_sha256": "fixture", "sandbox_id": "owned", "fsq_sources": {}},
        exchange,
        case_runner=run_case,
        application_probe=lambda _: {"application": domain, "program_files": [{"executable": "verified.exe"}]},
        processes_factory=lambda _, **kwargs: owner,
    )
    assert calls == [(domain, True)]
    assert result["status"] == "scored"
