# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from fsq_agent.adapters.cli import _wsb_workspace as workspace
from fsq_agent.config import workspace_revision


def test_legacy_mirror_preserves_workspace_relative_inputs_without_sharing_host_writes(tmp_path):
    host = tmp_path / "host"
    mirror = tmp_path / "lease" / "mirror"
    config = host / workspace.WINDOWS_CONFIG
    config.parent.mkdir(parents=True)
    config.write_text(yaml.safe_dump({"root_path": str(host)}), encoding="utf-8")
    original = config.read_bytes()
    for relative in (
        "cases/windows/hook.fsq.yaml",
        "cases/web/other.fsq.yaml",
        "knowledge/windows/notes.md",
        "knowledge/web/notes.md",
        "other/source.fsq.yaml",
        "scripts/setup.ps1",
        "scripts/fixtures/input.json",
        "cases/shared.ps1",
        ".git/config",
        ".fsq/config/config.web.yaml",
        ".fsq/runs/windows/previous/evidence",
        ".fsq/suites/previous/report.json",
    ):
        path = host / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(relative, encoding="utf-8")
    workspace.stage_workspace(mirror, host, tmp_path / "user", r"C:\mirror", quick=False, case_path=host / "other/source.fsq.yaml")
    (mirror / "scripts/setup.ps1").write_bytes(b"guest changes")
    assert config.read_bytes() == original
    assert yaml.safe_load((mirror / workspace.WINDOWS_CONFIG).read_bytes())["root_path"] == r"C:\mirror"
    assert (mirror / "cases/windows/hook.fsq.yaml").is_file()
    assert (mirror / "knowledge/windows/notes.md").is_file()
    assert (mirror / "other/source.fsq.yaml").is_file()
    assert (host / "scripts/setup.ps1").read_bytes() == b"scripts/setup.ps1"
    assert (mirror / "scripts/fixtures/input.json").read_bytes() == b"scripts/fixtures/input.json"
    assert (mirror / "cases/shared.ps1").is_file()
    assert not (mirror / "cases/web").exists()
    assert not (mirror / "knowledge/web").exists()
    assert not (mirror / ".fsq/config/config.web.yaml").exists()
    assert not (mirror / ".fsq/runs").exists()
    assert not (mirror / ".fsq/suites").exists()
    assert not (mirror / ".git").exists()


def _link(path: Path, target: Path) -> None:
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if os.name != "nt" or exc.winerror != 1314:
            raise
        pytest.skip("Creating symlinks requires Developer Mode or elevated privileges")


def test_legacy_staging_does_not_follow_optional_workspace_links(tmp_path):
    host = tmp_path / "host"
    config = host / workspace.WINDOWS_CONFIG
    config.parent.mkdir(parents=True)
    config.write_text("root_path: original", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "script.ps1").write_bytes(b"outside")
    _link(host / "redirected-directory", outside)
    _link(host / "redirected-file.ps1", outside / "script.ps1")

    mirror = tmp_path / "lease" / "mirror"
    workspace.stage_workspace(mirror, host, tmp_path / "user", r"C:\mirror", quick=False)
    assert not (mirror / "redirected-directory").is_symlink()
    assert not (mirror / "redirected-directory").exists()
    assert not (mirror / "redirected-file.ps1").is_symlink()
    assert not (mirror / "redirected-file.ps1").exists()
    assert (outside / "script.ps1").read_bytes() == b"outside"


def _case(path: Path, *hooks: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = {"schemaVersion": "fsq.ai-test/v1", "platform": "windows", "name": path.stem, "onCaseStart": [{"runCase": hook} for hook in hooks]}
    path.write_text(yaml.safe_dump(metadata), encoding="utf-8")
    return path


def test_disposable_replay_keeps_relative_case_paths_and_only_their_dependencies(tmp_path):
    host = tmp_path / "host"
    mirror = tmp_path / "mirror"
    selected = _case(host / "input/selected.fsq.yaml", "sibling.codex.yaml", "../unrelated.fsq.yaml", "notes.yaml")
    sibling = _case(host / "input/sibling.codex.yaml", r"nested\child.fsq.yaml")
    child = _case(host / "input/nested/child.fsq.yaml", "sibling.codex.yaml", ".fsq/private.fsq.yaml")
    second = _case(host / "other/selected.fsq.yaml")
    for relative in ("unrelated.fsq.yaml", "input/unrelated.fsq.yaml", "input/notes.yaml", "input/.fsq/private.fsq.yaml", "input/.git/private.fsq.yaml"):
        _case(host / relative)
    lease_state = host / "wsb-sandbox.json"
    lease_state.write_bytes(b"host lease state")

    workspace.stage_replay_sources(mirror, host, [selected, second])

    assert {path.relative_to(mirror) for path in mirror.rglob("*") if path.is_file()} == {path.relative_to(host) for path in (selected, sibling, child, second)}
    for source in (selected, sibling, child, second):
        assert (mirror / source.relative_to(host)).read_bytes() == source.read_bytes()
    assert lease_state.read_bytes() == b"host lease state"


def test_disposable_replay_stages_selected_run_candidate_outside_harvest_roots(tmp_path):
    host = tmp_path / "host"
    mirror = tmp_path / "mirror"
    run_inputs = tmp_path / "run-inputs"
    relative = Path(".fsq/runs/windows/existing-run")
    selected = _case(host / relative / "recorded.fsq.yaml", "dependency.fsq.yaml")
    dependency = _case(host / relative / "dependency.fsq.yaml")
    _case(host / relative / "unrelated.fsq.yaml")
    (host / relative / "recording.json").write_text("private metadata", encoding="utf-8")

    workspace.stage_replay_sources(mirror, host, [selected], run_inputs=run_inputs)

    assert {path.relative_to(run_inputs) for path in run_inputs.rglob("*") if path.is_file()} == {Path("existing-run") / source.name for source in (selected, dependency)}
    assert not (mirror / ".fsq/runs").exists()


def test_disposable_replay_rejects_redirected_relative_case_dependency(tmp_path):
    host = tmp_path / "host"
    selected = _case(host / "selected.fsq.yaml", "child.fsq.yaml")
    outside = _case(tmp_path / "child.fsq.yaml")
    _link(host / "child.fsq.yaml", outside)

    mirror = tmp_path / "mirror"
    with pytest.raises(OSError, match="Redirected"):
        workspace.stage_replay_sources(mirror, host, [selected])
    assert not (mirror / "child.fsq.yaml").exists()


def test_failed_publication_retains_run_and_descriptor_for_recovery(tmp_path):
    lease = tmp_path / "lease"
    mirror = lease / "mirror"
    host = tmp_path / "host"
    run = Path(".fsq/runs/windows/run-id")
    (mirror / run).mkdir(parents=True)
    (mirror / run / "evidence").write_bytes(b"evidence")
    (host / run).mkdir(parents=True)
    workspace.record_workspace(lease, mirror, host)
    with pytest.raises(FileExistsError, match="artifact identity"):
        workspace.harvest_workspace(lease)
    assert (mirror / run / "evidence").read_bytes() == b"evidence"
    (host / run).rmdir()
    workspace.harvest_workspace(lease)
    workspace.harvest_workspace(lease)
    assert (host / run / "evidence").read_bytes() == b"evidence"


def test_harvest_never_publishes_case_files_even_from_an_old_journal(tmp_path):
    lease = tmp_path / "lease"
    mirror = lease / "mirror"
    host = tmp_path / "host"
    candidate = mirror / "cases/windows/guest-only.fsq.yaml"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"guest-only")
    workspace.record_workspace(lease, mirror, host)
    journal = lease / ".workspace-publication.json"
    descriptor = json.loads(journal.read_text(encoding="utf-8"))
    assert descriptor == {"host": str(host), "mirror": "mirror"}
    descriptor["existing_cases"] = []
    journal.write_text(json.dumps(descriptor), encoding="utf-8")

    workspace.harvest_workspace(lease)

    assert candidate.read_bytes() == b"guest-only"
    assert not host.exists()


def test_clear_partial_mirror_removes_contents_but_keeps_mapped_root(tmp_path, monkeypatch):
    host = tmp_path / "host"
    config = host / workspace.WINDOWS_CONFIG
    config.parent.mkdir(parents=True)
    config.write_text("root_path: original", encoding="utf-8")
    script = host / "scripts/input.ps1"
    script.parent.mkdir()
    script.write_bytes(b"input")
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    mapped_identity = mirror.stat().st_ino
    rename = Path.rename
    moves = 0

    def interrupt_second_move(path, destination):
        nonlocal moves
        moves += 1
        if moves == 2:
            raise OSError("workspace staging interrupted")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt_second_move)
        with pytest.raises(OSError, match="staging interrupted"):
            workspace.stage_workspace(mirror, host, tmp_path / "user", r"C:\mirror", quick=False)
    assert len(list(mirror.iterdir())) == 1

    workspace.clear_workspace_mirror(mirror)
    workspace.clear_workspace_mirror(mirror)
    assert not list(mirror.iterdir())
    assert mirror.stat().st_ino == mapped_identity
    workspace.stage_workspace(mirror, host, tmp_path / "user", r"C:\mirror", quick=False)
    assert (mirror / workspace.WINDOWS_CONFIG).is_file()


def test_clear_mirror_unlinks_redirected_entries_without_traversing_them(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_bytes(b"exterior data")
    mirror = tmp_path / "mirror"
    (mirror / "nested").mkdir(parents=True)
    _link(mirror / "redirected-directory", outside)
    _link(mirror / "nested/redirected-file", sentinel)

    workspace.clear_workspace_mirror(mirror)

    assert not list(mirror.iterdir())
    assert sentinel.read_bytes() == b"exterior data"
    _link(mirror / "redirected-root", outside)
    with pytest.raises(OSError, match="Redirected"):
        workspace.clear_workspace_mirror(mirror / "redirected-root")
    assert sentinel.read_bytes() == b"exterior data"


def test_quick_test_returns_revision_of_verified_host_document(tmp_path, monkeypatch):
    user_root = tmp_path / "user"
    host = user_root / "quick-test"
    config = host / workspace.WINDOWS_CONFIG
    config.parent.mkdir(parents=True)
    original = yaml.safe_dump({"name": "quick-test", "root_path": str(host)}).encode()
    config.write_bytes(original)
    revision = workspace_revision(config)
    monkeypatch.setattr(workspace, "find_quick_test_workspace", lambda root: SimpleNamespace(root_path=host))

    def load(platform, target, root):
        assert (platform, target, root) == ("windows", None, user_root)
        assert config.read_bytes() == original
        return "quick-test", revision, None

    monkeypatch.setattr(workspace, "load_quick_test_workspace_settings", load)
    staged = workspace.stage_workspace(tmp_path / "mirror", host, user_root, r"C:\mirror", quick=True)
    assert staged == workspace.WorkspaceStage(True, revision)
    assert config.read_bytes() == original


def test_missing_quick_test_document_remains_a_seed_case(tmp_path, monkeypatch):
    user_root = tmp_path / "user"
    host = user_root / "quick-test"
    monkeypatch.setattr(workspace, "find_quick_test_workspace", lambda root: None)
    mirror = tmp_path / "mirror"
    assert workspace.stage_workspace(mirror, host, user_root, r"C:\mirror", quick=True) == workspace.WorkspaceStage(False)
    assert mirror.is_dir()
    assert not host.exists()


def test_replay_harvests_suite_and_keeps_existing_reports(tmp_path):
    lease = tmp_path / "lease"
    mirror = lease / "mirror"
    host = tmp_path / "host"
    old = host / ".fsq/suites/old-suite"
    new = mirror / ".fsq/suites/new-suite"
    for path in (old, new):
        path.mkdir(parents=True)
        (path / "report.json").write_text(path.name, encoding="utf-8")
    workspace.record_workspace(lease, mirror, host)
    workspace.harvest_workspace(lease, clear=True)
    assert (old / "report.json").read_text(encoding="utf-8") == "old-suite"
    assert (host / ".fsq/suites/new-suite/report.json").read_text(encoding="utf-8") == "new-suite"
    assert not list(mirror.iterdir())


def test_quick_test_rejects_host_document_not_matching_verified_revision(tmp_path, monkeypatch):
    user_root = tmp_path / "user"
    host = user_root / "quick-test"
    config = host / workspace.WINDOWS_CONFIG
    config.parent.mkdir(parents=True)
    config.write_text("root_path: original", encoding="utf-8")
    revision = workspace_revision(config)
    config.write_text("root_path: changed", encoding="utf-8")
    monkeypatch.setattr(workspace, "find_quick_test_workspace", lambda root: SimpleNamespace(root_path=host))
    monkeypatch.setattr(workspace, "load_quick_test_workspace_settings", lambda *args: ("quick-test", revision, None))
    mirror = tmp_path / "mirror"
    with pytest.raises(OSError, match="changed"):
        workspace.stage_workspace(mirror, host, user_root, r"C:\mirror", quick=True)
    assert not (mirror / workspace.WINDOWS_CONFIG).exists()
