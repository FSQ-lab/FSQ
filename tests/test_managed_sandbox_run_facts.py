# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import stat
from types import SimpleNamespace

import pytest

from fsq_agent.config import create_workspace, create_workspace_at_root, find_quick_test_workspace
from fsq_agent.config._workspace import _quick_test_workspace_snapshot
from fsq_agent.execution import RunLifecycleService, RunSource, allocate_run, load_run_metadata, sandbox_run_provenance, transition_run
from fsq_agent.models import ConfigurationError, WindowsWorkspaceTarget, WorkspacePlatformCreateInput


@pytest.mark.parametrize("reused", [True, False, None])
@pytest.mark.parametrize("mode", ["explore", "strict"])
def test_sandbox_run_fact_persists_from_allocation_to_terminal(tmp_path, monkeypatch, reused, mode):
    monkeypatch.setenv("SANDBOX_REUSED", "true")
    source = RunSource(kind="goal", goal_summary="example")
    with sandbox_run_provenance(reused):
        metadata = allocate_run(workspace=tmp_path, workspace_name="example", platform="windows", source_id="example", mode=mode, source=source)
    run_dir = tmp_path / ".fsq" / "runs" / "windows" / metadata.run_id
    expected = {} if reused is None else {"sandbox_reused": reused}
    assert load_run_metadata(run_dir).provenance == expected

    metadata = RunLifecycleService.snapshot_sources(run_dir, metadata, sources={}, configuration={"sandbox_reused": not reused})
    metadata = transition_run(run_dir, metadata, "error")
    persisted = load_run_metadata(run_dir)
    assert persisted == metadata
    assert {key: value for key, value in persisted.provenance.items() if key == "sandbox_reused"} == expected
    assert "sandbox_reused" not in persisted.provenance["configuration"]
    if reused is not None:
        assert persisted.provenance["sandbox_reused"] is reused

    native = allocate_run(workspace=tmp_path, workspace_name="example", platform="windows", source_id="native", mode=mode, source=source)
    assert "sandbox_reused" not in native.provenance


def test_sandbox_run_fact_persists_when_execution_creates_metadata(tmp_path):
    with sandbox_run_provenance(False):
        RunLifecycleService.ensure_run(tmp_path, run_id="single", platform="windows", mode="strict", source=RunSource(kind="case", case_id="single"))
    assert load_run_metadata(tmp_path).provenance["sandbox_reused"] is False


@pytest.fixture
def windows_target(tmp_path):
    executable = tmp_path / "app.exe"
    executable.touch()
    return WindowsWorkspaceTarget(app_path=executable)


def test_first_quick_test_init_preserves_reserved_file(tmp_path, windows_target):
    root = tmp_path / "quick-test"
    root.mkdir()
    lease = root / "wsb-sandbox.json"
    contents = b"not interpreted as lease JSON\x00"
    lease.write_bytes(contents)
    before = lease.stat()

    _, initialized_root, _, _ = _quick_test_workspace_snapshot("windows", windows_target, tmp_path)

    assert initialized_root == root.resolve()
    after = lease.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert lease.read_bytes() == contents


@pytest.mark.parametrize("obstruction", ["unrelated", "wrong_case", "directory", "symlink", "reparse", "additional"])
def test_first_quick_test_init_rejects_non_reserved_contents(tmp_path, monkeypatch, obstruction, windows_target):
    root = tmp_path / "quick-test"
    root.mkdir()
    lease = root / "wsb-sandbox.json"
    if obstruction in {"unrelated", "additional"}:
        (root / "other.json").touch()
    if obstruction == "wrong_case":
        (root / "WSB-Sandbox.json").touch()
    elif obstruction == "directory":
        lease.mkdir()
    elif obstruction == "symlink":
        target = tmp_path / "external.json"
        target.touch()
        try:
            lease.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"Symlink creation unavailable: {exc}")
    elif obstruction in {"additional", "reparse"}:
        lease.touch()
    if obstruction == "reparse":
        lstat = type(lease).lstat

        def fake_lstat(path):
            info = lstat(path)
            if path == lease:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        monkeypatch.setattr(type(lease), "lstat", fake_lstat)

    with pytest.raises(ConfigurationError) as error:
        _quick_test_workspace_snapshot("windows", windows_target, tmp_path)

    assert error.value.context["workspace_failure"] == "identity_conflict"
    assert find_quick_test_workspace(tmp_path) is None
    assert not (root / ".fsq").exists()


def test_ordinary_create_keeps_nonempty_directory_semantics(tmp_path, windows_target):
    root = tmp_path / "quick-test"
    root.mkdir()
    (root / "wsb-sandbox.json").touch()
    platforms = [WorkspacePlatformCreateInput(platform="windows", target=windows_target, env={})]
    with pytest.raises(ConfigurationError, match="must be empty"):
        create_workspace_at_root(root_path=root, name="quick-test", platforms=platforms, user_config_root=tmp_path)
    status = create_workspace(selected_path=root, name="regular", platforms=platforms, user_config_root=tmp_path)
    assert status.root_path.samefile(root / "regular")
