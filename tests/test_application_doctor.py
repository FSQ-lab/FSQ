# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from fsq_agent.application import ApplicationError, DoctorRequest, diagnose_workspace
from fsq_agent.config import list_workspace_registry, load_workspace_platform_settings
from fsq_agent.models import ConfigurationError, PlatformPrerequisiteCheck, PlatformRuntimeCheck, WorkspacePlatformStatus, WorkspaceRegistryEntry, WorkspaceStatus
from fsq_agent.providers import ProviderReadiness


def _platform(platform: str, root: Path, status: str = "available") -> WorkspacePlatformStatus:
    return WorkspacePlatformStatus(
        platform=platform,
        config_path=root / ".fsq" / "config" / f"config.{platform}.yaml",
        status=status,
        message="available" if status == "available" else "damaged",
        action=None if status == "available" else f"Repair config.{platform}.yaml manually.",
    )


def _settings(platform: str):
    return SimpleNamespace(harness=SimpleNamespace(platform=platform))


def _base(monkeypatch: pytest.MonkeyPatch, root: Path, platforms: list[WorkspacePlatformStatus]) -> None:
    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", lambda: [WorkspaceRegistryEntry(name="checkout", root_path=root)])
    monkeypatch.setattr(
        "fsq_agent.application.doctor.inspect_registered_workspace",
        lambda _name, **_kwargs: WorkspaceStatus(name="checkout", root_path=root, status="partial", message="checked", platforms=platforms),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.load_workspace_platform_settings", lambda _root, platform: _settings(platform))
    monkeypatch.setattr("fsq_agent.application.doctor.validate_strict_core_settings", lambda _settings: None)
    monkeypatch.setattr("fsq_agent.application.doctor.CapabilityDefinitionFactory.platform_definitions", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("fsq_agent.application.doctor.CommonPlatformTools.capability_definitions", list)
    monkeypatch.setattr("fsq_agent.application.doctor.check_dynamic_agent_readiness", lambda _settings: (True, "ready", ""))
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check",
        lambda _self, platform: PlatformRuntimeCheck(platform=platform, status="ready", ready=True, message="ready"),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_target_configuration", lambda *_args: (True, "ready", ""))
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_target_availability", lambda *_args: (True, "ready", ""))
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites", lambda *_args: ())
    monkeypatch.setattr(
        "fsq_agent.application.doctor.check_provider_readiness",
        lambda _settings: ProviderReadiness(
            ready=True,
            session_status="session_available",
            code="provider_session_available",
            message="ready",
            action="",
        ),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.check_case_suggestion_readiness", lambda _settings: (True, "ready", ""))


def test_doctor_reports_configured_platforms_in_canonical_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("macos", tmp_path), _platform("android", tmp_path), _platform("web", tmp_path)])

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert result.status == "ready"
    assert [item.platform for item in result.platforms] == ["android", "web", "macos"]
    assert all(item.commands.case_test.status == "ready" for item in result.platforms)


def test_configured_diagnosis_keeps_original_serialized_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("web", tmp_path)])
    platform = diagnose_workspace(DoctorRequest(current_directory=tmp_path)).platforms[0]
    assert platform.commands.case_create.status == "ready"
    assert set(platform.model_dump(mode="json")) == {"platform", "target_id", "status", "prerequisites", "checks", "commands"}


def test_doctor_reads_valid_registry_when_writable_lock_access_is_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_root = tmp_path / "checkout"
    workspace_root.mkdir()
    user_root = tmp_path / "user"
    user_root.mkdir()
    config_path = user_root / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "version": 3,
                "provider": None,
                "workspaces": [{"name": "checkout", "root_path": str(workspace_root)}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _base(monkeypatch, workspace_root, [_platform("web", workspace_root)])
    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", lambda: list_workspace_registry(user_root))
    original_open = Path.open

    def deny_writable_lock(path: Path, mode: str = "r", *args, **kwargs):
        if path == user_root / ".config.lock" and any(flag in mode for flag in ("a", "w", "+")):
            raise PermissionError("read-only sandbox denies writable lock access")
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_writable_lock)
    before = config_path.read_bytes()

    result = diagnose_workspace(DoctorRequest(current_directory=workspace_root))

    assert result.status == "ready"
    assert config_path.read_bytes() == before
    assert not (user_root / ".config.lock").exists()


def test_provider_failure_keeps_case_test_ready_and_ai_commands_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("web", tmp_path)])
    monkeypatch.setattr(
        "fsq_agent.application.doctor.check_provider_readiness",
        lambda _settings: ProviderReadiness(
            ready=False,
            session_status="temporarily_unavailable",
            code="provider_temporarily_unavailable",
            message="Provider unavailable.",
            action="Configure Provider.",
        ),
    )

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    platform = result.platforms[0]
    assert result.status == "partial"
    assert platform.commands.case_test.status == "ready"
    assert platform.commands.case_test_suggest.status == "unavailable"
    assert platform.commands.case_create.status == "unavailable"
    assert result.actions == ("Configure Provider.",)


def test_doctor_projects_macos_prerequisites_and_collects_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("macos", tmp_path)])
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites",
        lambda *_args: (
            PlatformPrerequisiteCheck(identifier="xcode_installation", status="unavailable", message="Full Xcode is unavailable.", action="Install full Xcode from the Mac App Store."),
            PlatformPrerequisiteCheck(
                identifier="appium_connect_runtime",
                status="unavailable",
                message="Managed Appium runtime is uninitialized.",
                action="Initialize the managed Appium runtime.",
            ),
        ),
    )

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert [item.identifier for item in result.platforms[0].prerequisites] == ["xcode_installation", "appium_connect_runtime"]
    assert result.actions[:2] == ("Install full Xcode from the Mac App Store.", "Initialize the managed Appium runtime.")


def test_doctor_reuses_one_prerequisite_snapshot_for_target_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("macos", tmp_path)])
    calls = []
    facts = (PlatformPrerequisiteCheck(identifier="appium_connect_runtime", status="ready", message="ready"),)
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites", lambda *_args: calls.append("prerequisites") or facts)
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check_target_availability",
        lambda _self, _settings, supplied: calls.append(supplied) or (True, "ready", ""),
    )

    diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert calls == ["prerequisites", facts]


def test_doctor_isolates_prerequisite_diagnostic_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("macos", tmp_path)])
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_prerequisites", lambda *_args: (_ for _ in ()).throw(RuntimeError("secret detail")))

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    prerequisite = result.platforms[0].prerequisites[0]
    assert prerequisite.identifier == "prerequisite_diagnostics"
    assert prerequisite.status == "error"
    assert "secret detail" not in result.model_dump_json()


def test_doctor_loads_persisted_workspace_target_instead_of_preset_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = tmp_path / "Google Chrome" / "chrome"
    browser.parent.mkdir()
    browser.write_text("", encoding="utf-8")
    browser.chmod(0o755)
    config_dir = tmp_path / ".fsq" / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.web.yaml").write_text(
        "\n".join(
            (
                "version: 2",
                "name: checkout",
                f"root_path: {tmp_path}",
                "platform: web",
                "target:",
                "  browser_channel: chrome",
                f"  browser_executable_path: {browser}",
                "env: {}",
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", lambda: [WorkspaceRegistryEntry(name="checkout", root_path=tmp_path)])
    monkeypatch.setattr(
        "fsq_agent.application.doctor.inspect_registered_workspace",
        lambda _name, **_kwargs: WorkspaceStatus(name="checkout", root_path=tmp_path, status="available", message="checked", platforms=[_platform("web", tmp_path)]),
    )
    monkeypatch.setattr(
        "fsq_agent.application.doctor.load_workspace_platform_settings",
        lambda root, platform: load_workspace_platform_settings(root, platform, tmp_path / "user-config"),
    )
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check", lambda _self, platform: PlatformRuntimeCheck(platform=platform, status="ready", ready=True, message="ready"))
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check_target_configuration", lambda _self, settings: (settings.harness.web.browser_executable_path == browser, "checked", "repair")
    )
    monkeypatch.setattr("fsq_agent.application.doctor.PlatformRuntimeService.check_target_availability", lambda *_args: (True, "ready", ""))
    monkeypatch.setattr("fsq_agent.application.doctor.validate_strict_core_settings", lambda _settings: None)
    monkeypatch.setattr("fsq_agent.application.doctor.CapabilityDefinitionFactory.platform_definitions", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("fsq_agent.application.doctor.CommonPlatformTools.capability_definitions", list)
    monkeypatch.setattr("fsq_agent.application.doctor.check_provider_readiness", lambda _settings: (False, "unconfigured", "configure"))
    monkeypatch.setattr("fsq_agent.application.doctor.check_case_suggestion_readiness", lambda _settings: (False, "unconfigured", "configure"))
    monkeypatch.setattr("fsq_agent.application.doctor.check_dynamic_agent_readiness", lambda _settings: (False, "unconfigured", "configure"))

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert result.platforms[0].checks.target_configuration.status == "ready"
    assert result.platforms[0].commands.case_test.status == "ready"


def test_damaged_platform_does_not_abort_other_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("android", tmp_path, "unavailable"), _platform("web", tmp_path)])

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert result.status == "partial"
    assert result.platforms[0].status == "unavailable"
    assert result.platforms[1].status == "ready"


def test_component_exception_is_safe_and_other_checks_continue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("web", tmp_path)])

    def fail(_settings):
        raise RuntimeError("secret backend detail")

    monkeypatch.setattr("fsq_agent.application.doctor.check_provider_readiness", fail)
    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))
    payload = result.model_dump_json()

    assert result.platforms[0].checks.provider.status == "error"
    assert result.platforms[0].checks.strict_core.status == "ready"
    assert "secret backend detail" not in payload


def test_target_configuration_failure_is_error_not_external_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("web", tmp_path)])
    monkeypatch.setattr(
        "fsq_agent.application.doctor.PlatformRuntimeService.check_target_configuration",
        lambda *_args: (False, "Target configuration is invalid.", "Repair Target configuration."),
    )

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    detail = result.platforms[0].checks.target_configuration
    assert detail.status == "error"
    assert detail.code == "doctor.target_configuration_invalid"


def test_doctor_unregistered_current_directory_runs_zero_workspace_host_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [])
    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", list)
    monkeypatch.setattr("fsq_agent.application.doctor.load_platform_settings", lambda platform, *_args, **_kwargs: _settings(platform))

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path, platform="web"))
    assert result.workspace.name == "host"
    assert result.workspace.root == tmp_path.resolve()
    assert [item.platform for item in result.platforms] == ["web"]
    assert result.platforms[0].checks.configuration.status == "pending"
    assert not (tmp_path / ".fsq").exists()


def test_doctor_zero_workspace_rejects_sandbox_wsb_with_non_windows_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", list)

    with pytest.raises(ApplicationError) as error:
        diagnose_workspace(DoctorRequest(current_directory=tmp_path, platform="web", sandbox="wsb"))

    assert error.value.category.value == "request_validation"

def test_doctor_preserves_safe_registry_configuration_error_without_copying_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_registry():
        raise ConfigurationError(
            "Workspace registry document is invalid.",
            context={"path": "secret-registry-path", "raw": "secret-registry-value"},
        )

    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", fail_registry)

    with pytest.raises(ApplicationError) as error:
        diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert error.value.code.value == "configuration.invalid"
    assert error.value.category.value == "workspace_configuration"
    assert error.value.message == "Workspace registry document is invalid."
    assert error.value.details == {"stage": "workspace_registry"}
    assert "secret-registry" not in str(error.value.to_record())


@pytest.mark.parametrize(
    ("failure_stage", "expected_stage"),
    [("registry", "workspace_registry"), ("inventory", "workspace_inventory")],
)
def test_doctor_classifies_unexpected_trust_chain_exceptions_as_safe_internal_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    expected_stage: str,
) -> None:
    sentinel = "private-unexpected-detail"

    def fail():
        raise RuntimeError(sentinel)

    if failure_stage == "registry":
        monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", fail)
    else:
        monkeypatch.setattr(
            "fsq_agent.application.doctor.list_workspace_registry",
            lambda: [WorkspaceRegistryEntry(name="checkout", root_path=tmp_path)],
        )
        monkeypatch.setattr("fsq_agent.application.doctor.inspect_registered_workspace", lambda *_args, **_kwargs: fail())

    with pytest.raises(ApplicationError) as error:
        diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert error.value.code.value == "internal.error"
    assert error.value.category.value == "internal"
    assert error.value.message == "FSQ could not complete Workspace diagnostics safely."
    assert error.value.details == {"stage": expected_stage, "exception_type": "RuntimeError"}
    assert sentinel not in str(error.value.to_record())


def test_doctor_preserves_safe_inventory_configuration_error_with_distinct_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "fsq_agent.application.doctor.list_workspace_registry",
        lambda: [WorkspaceRegistryEntry(name="checkout", root_path=tmp_path)],
    )

    def fail_inventory(*_args, **_kwargs):
        raise ConfigurationError(
            "Registered Workspace inventory is invalid.",
            context={"name": "secret-workspace-name", "config": "secret-config-value"},
        )

    monkeypatch.setattr("fsq_agent.application.doctor.inspect_registered_workspace", fail_inventory)

    with pytest.raises(ApplicationError) as error:
        diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert error.value.message == "Registered Workspace inventory is invalid."
    assert error.value.details == {"stage": "workspace_inventory"}
    assert "secret-" not in str(error.value.to_record())


@pytest.mark.parametrize(
    ("root_matches", "platforms", "reason"),
    [
        (False, [_platform("web", Path.cwd())], "workspace_root_mismatch"),
        (True, [], "workspace_inventory_empty"),
    ],
)
def test_doctor_inventory_postcondition_failure_has_only_safe_fixed_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root_matches: bool,
    platforms: list[WorkspacePlatformStatus],
    reason: str,
) -> None:
    registered_root = tmp_path
    inventory_root = registered_root if root_matches else tmp_path / "secret-actual-root"
    monkeypatch.setattr(
        "fsq_agent.application.doctor.list_workspace_registry",
        lambda: [WorkspaceRegistryEntry(name="secret-workspace-name", root_path=registered_root)],
    )
    monkeypatch.setattr(
        "fsq_agent.application.doctor.inspect_registered_workspace",
        lambda *_args, **_kwargs: WorkspaceStatus(
            name="secret-inventory-name",
            root_path=inventory_root,
            status="available",
            message="secret-config-message",
            platforms=platforms,
        ),
    )

    with pytest.raises(ApplicationError) as error:
        diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert error.value.code.value == "configuration.invalid"
    assert error.value.category.value == "workspace_configuration"
    assert error.value.details == {"stage": "workspace_inventory", "reason": reason}
    record = str(error.value.to_record())
    assert "secret-" not in record
    assert str(inventory_root) not in record


def test_doctor_result_collections_are_immutable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("web", tmp_path)])

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert isinstance(result.platforms, tuple)
    assert isinstance(result.actions, tuple)


@pytest.mark.parametrize("defect", ["missing_app", "wrong_name", "wrong_root", "malformed_yaml"])
def test_doctor_distinguishes_missing_target_from_untrusted_config(tmp_path: Path, monkeypatch, defect: str) -> None:
    from fsq_agent.config import inspect_registered_workspace
    from fsq_agent.environments import PlatformRuntimeService

    config_dir = tmp_path / ".fsq" / "config"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "config.macos.yaml"
    document = {
        "version": 2,
        "name": "checkout",
        "root_path": str(tmp_path),
        "platform": "macos",
        "target": {"app_path": str(tmp_path / "Deleted.app"), "bundle_id": "com.example.app"},
        "env": {},
    }
    if defect == "wrong_name":
        document["name"] = "other-workspace"
    if defect == "wrong_root":
        document["root_path"] = str(tmp_path / "elsewhere")
    config_path.write_text("[broken:" if defect == "malformed_yaml" else yaml.safe_dump(document), encoding="utf-8")
    original = config_path.read_bytes()
    registry = [WorkspaceRegistryEntry(name="checkout", root_path=tmp_path)]
    monkeypatch.setattr("fsq_agent.application.doctor.list_workspace_registry", lambda: registry)
    monkeypatch.setattr("fsq_agent.config._workspace.list_workspace_registry", lambda *_args: registry)
    monkeypatch.setattr("fsq_agent.config._loader.refresh_provider_settings", lambda settings, *_args: settings)
    monkeypatch.setattr("fsq_agent.application.doctor.check_provider_readiness", lambda *_args: (False, "unconfigured", "configure"))
    monkeypatch.setattr("fsq_agent.application.doctor.check_case_suggestion_readiness", lambda *_args: (False, "unconfigured", "configure"))
    monkeypatch.setattr("fsq_agent.environments._service.platform.system", lambda: "Darwin")
    monkeypatch.setattr("fsq_agent.environments.providers._macos._active_developer_directory", lambda: None)
    monkeypatch.setattr("fsq_agent.environments.providers._macos._full_xcode_path", lambda: None)
    monkeypatch.setattr("fsq_agent.environments.providers._macos._resolve_first_host_executable", lambda _name: None)
    monkeypatch.setattr(PlatformRuntimeService, "check", lambda _self, platform: PlatformRuntimeCheck(platform=platform, ready=True, status="ready", message="ready"))

    assert inspect_registered_workspace("checkout").platforms[0].status == "unavailable"
    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path)).platforms[0]
    if defect == "missing_app":
        assert result.checks.configuration.status == "ready"
        assert len(result.prerequisites) == 5
        assert next(item for item in result.prerequisites if item.identifier == "application_path").status == "unavailable"
    else:
        assert result.checks.configuration.status == "error"
        assert result.prerequisites == ()
    assert result.commands.case_test.status == "unavailable"
    assert config_path.read_bytes() == original


def test_doctor_warns_when_multiple_distinct_fsq_executables_exist_on_windows_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fsq_agent.application.doctor import _detect_fsq_path_shadowing_warnings

    uv_bin = tmp_path / "uv-bin"
    pip_scripts = tmp_path / "python-scripts"
    uv_bin.mkdir()
    pip_scripts.mkdir()
    uv_fsq = uv_bin / "fsq.exe"
    pip_fsq = pip_scripts / "fsq.EXE"
    uv_fsq.write_text("uv", encoding="utf-8")
    pip_fsq.write_text("pip", encoding="utf-8")

    path_env = f'"{uv_bin}";{pip_scripts};{uv_bin}'
    warnings = _detect_fsq_path_shadowing_warnings(path_env=path_env, pathext_env=".COM;.EXE;.BAT;.CMD", is_windows=True)

    assert len(warnings) == 1
    assert f"active={uv_fsq}" in warnings[0]
    assert f"shadowed={pip_fsq}" in warnings[0]
    assert "uv tool install fsq-agent" in warnings[0]
    assert warnings[0].count(str(uv_fsq)) == 1


def test_doctor_deduplicates_repeated_path_entries_and_samefile_aliases(tmp_path: Path) -> None:
    from fsq_agent.application.doctor import _detect_fsq_path_shadowing_warnings

    uv_bin = tmp_path / "uv-bin"
    uv_bin.mkdir()
    uv_fsq = uv_bin / "fsq.exe"
    uv_fsq.write_text("uv", encoding="utf-8")

    # Repeated entries, case variations, quoted segments, and dot segments resolve to one file.
    path_env = f'{uv_bin};"{uv_bin}";{uv_bin / "."};{str(uv_bin).upper()}'
    assert _detect_fsq_path_shadowing_warnings(path_env=path_env, pathext_env=".EXE;.CMD", is_windows=True) == ()

    # Non-PATHEXT sibling file is ignored on Windows.
    (uv_bin / "fsq.txt").write_text("not executable", encoding="utf-8")
    assert _detect_fsq_path_shadowing_warnings(path_env=str(uv_bin), pathext_env=".EXE;.CMD", is_windows=True) == ()

    # Hardlink alias in another PATH directory resolves to the same file and must not warn.
    alias_dir = tmp_path / "alias-bin"
    alias_dir.mkdir()
    alias_fsq = alias_dir / "fsq.exe"
    os.link(uv_fsq, alias_fsq)
    assert _detect_fsq_path_shadowing_warnings(path_env=f"{uv_bin};{alias_dir}", pathext_env=".EXE;.CMD", is_windows=True) == ()


def test_doctor_preserves_posix_empty_path_component_as_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fsq_agent.application.doctor import _detect_fsq_path_shadowing_warnings

    cwd_dir = tmp_path / "cwd"
    other_dir = tmp_path / "usr-local-bin"
    cwd_dir.mkdir()
    other_dir.mkdir()
    cwd_fsq = cwd_dir / "fsq"
    other_fsq = other_dir / "fsq"
    cwd_fsq.write_text("#!/bin/sh\n", encoding="utf-8")
    other_fsq.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr("fsq_agent.application.doctor.os.access", lambda _path, _mode: True)
    other_rel = Path("..") / "usr-local-bin"

    warnings = _detect_fsq_path_shadowing_warnings(path_env=f":{other_rel}", is_windows=False)

    assert len(warnings) == 1
    assert "active=fsq;" in warnings[0]
    assert f"shadowed={other_rel / 'fsq'}" in warnings[0]


def test_diagnose_workspace_surfaces_path_shadowing_warning_without_altering_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _base(monkeypatch, tmp_path, [_platform("web", tmp_path)])
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    first_exe = first_dir / "fsq.exe"
    second_exe = second_dir / "fsq.cmd"
    first_exe.write_text("first", encoding="utf-8")
    second_exe.write_text("second", encoding="utf-8")

    monkeypatch.setenv("PATH", f"{first_dir};{second_dir}")
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    monkeypatch.setattr("fsq_agent.application.doctor._is_windows_host", lambda: True)

    result = diagnose_workspace(DoctorRequest(current_directory=tmp_path))

    assert result.status == "ready"
    assert len(result.warnings) == 1
    assert str(first_exe) in result.warnings[0]
    assert str(second_exe) in result.warnings[0]
