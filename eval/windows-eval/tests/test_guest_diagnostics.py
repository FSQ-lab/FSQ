# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import sys
from types import SimpleNamespace

from guest_runner import application_diagnostics, existing_application_directories, guest_user_document, preserve_notepad_text, stage_guest_configuration
from native_rules import NativeEnvironment


def test_present_file_without_candidate_is_not_reported_as_discovered(tmp_path):
    path = tmp_path / "notepad.exe"
    path.write_bytes(b"fixture")
    catalogue = [SimpleNamespace(id="notepad", path_candidates=[str(path)])]
    inventory = SimpleNamespace(status="complete", code=None, candidates=[])
    result = application_diagnostics(inventory, catalogue)
    assert result["notepad_files"] == [{"path": str(path), "exists": True, "is_file": True}]
    assert result["candidates"] == []
    assert result["score"] is None


def test_missing_file_and_successful_candidate_are_distinct(tmp_path):
    path = tmp_path / "notepad.exe"
    candidate = SimpleNamespace(label="Notepad", identity=str(path), app_path=path, private_token="never-export")
    catalogue = [SimpleNamespace(id="notepad", path_candidates=[str(path)])]
    result = application_diagnostics(SimpleNamespace(status="complete", code=None, candidates=[candidate]), catalogue)
    assert not result["notepad_files"][0]["exists"]
    assert result["candidates"] == [{"label": "Notepad", "identity": str(path), "app_path": str(path)}]


def test_failed_discovery_is_explicit():
    result = application_diagnostics(SimpleNamespace(status="failed", code="discovery_failed", candidates=[]), [])
    assert result["status"] == "blocked_discovery"
    assert result["inventory_code"] == "discovery_failed"


def test_guest_config_keeps_provider_but_never_host_workspace_paths():
    provider = {"type": "github_copilot", "model": "fixture"}
    original = {"version": 3, "provider": provider, "workspaces": [{"name": "quick-test", "root_path": r"C:\Users\host\.fsq\quick-test"}]}
    document = guest_user_document(original)
    assert document == {"version": 3, "provider": provider, "workspaces": []}
    assert original["workspaces"][0]["root_path"] == r"C:\Users\host\.fsq\quick-test"


def test_provider_api_locks_only_writable_guest_copy(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot"
    destination = tmp_path / "guest"
    snapshot.mkdir()
    (snapshot / "auth").mkdir()
    original = {"provider": {"type": "fixture"}, "workspaces": [{"name": "host"}]}
    (snapshot / "config.yaml").write_text(json.dumps(original))
    (snapshot / "auth" / "fixture.json").write_text("{}")

    def load_provider(root):
        assert root == destination
        assert (root / "auth" / "fixture.json").exists()
        (root / ".lock").write_bytes(b"")
        return SimpleNamespace(model_dump=lambda **_: original)

    monkeypatch.setitem(sys.modules, "fsq_agent.config", SimpleNamespace(load_user_provider_config=load_provider))
    monkeypatch.setitem(sys.modules, "yaml", SimpleNamespace(safe_dump=lambda value, **_: json.dumps(value)))
    stage_guest_configuration(snapshot, destination)
    assert json.loads((destination / "config.yaml").read_text())["workspaces"] == []
    assert json.loads((snapshot / "config.yaml").read_text()) == original
    assert not (snapshot / ".lock").exists()


def test_notepad_evidence_preserves_exact_text_after_guest_cleanup(tmp_path):
    environment = NativeEnvironment(tmp_path / "cache")
    environment.cache_file("draft.txt").write_bytes(b"This is a draft.")
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    config = {
        "related_apps": ["notepad"],
        "evaluator": {"result": {"type": "vm_file", "dest": "draft.txt"}, "expected": {"type": "cloud_file", "dest": "gold.txt"}},
    }
    evidence = preserve_notepad_text(config, environment, exchange)
    assert (exchange / evidence[0]["path"]).read_bytes() == b"This is a draft."
    assert evidence[0]["bytes"] == 16
    assert evidence[1]["status"] == "not_cached"


def test_evidence_does_not_export_other_application_cache(tmp_path):
    environment = NativeEnvironment(tmp_path / "cache")
    assert preserve_notepad_text({"related_apps": ["chrome"]}, environment, tmp_path) == []


def test_guest_application_search_path_requires_installed_executable(tmp_path):
    assert existing_application_directories(tmp_path) == []
    directory = tmp_path / "Google" / "Chrome" / "Application"
    directory.mkdir(parents=True)
    (directory / "chrome.exe").write_bytes(b"fixture")
    assert existing_application_directories(tmp_path) == [str(directory)]
