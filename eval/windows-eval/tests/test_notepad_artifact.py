# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import hashlib
import json
from types import SimpleNamespace

import notepad_artifact
import pytest
from diagnostics import SandboxFailure


@pytest.fixture
def artifact(tmp_path, monkeypatch):
    monkeypatch.setattr(notepad_artifact, "EVAL_ROOT", tmp_path)
    directory = tmp_path / "apps" / "notepad" / "1.2.3.4"
    directory.mkdir(parents=True)
    binary = directory / "notepad.exe"
    binary.write_bytes(b"fixture")
    manifest = {
        "application": "notepad",
        "variant": "windows-win32",
        "version": "1.2.3.4",
        "source": {"kind": "installed_windows_component", "publisher": "Microsoft Windows", "signature_status": "Valid"},
        "files": [{"path": "notepad.exe", "sha256": hashlib.sha256(b"fixture").hexdigest()}],
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def test_pinned_manifest_validates_actual_file_bytes(artifact):
    assert notepad_artifact.load_artifact(artifact)["version"] == "1.2.3.4"
    (artifact / "notepad.exe").write_bytes(b"changed")
    with pytest.raises(ValueError, match="identity mismatch"):
        notepad_artifact.load_artifact(artifact)


def test_unverified_source_is_rejected(artifact):
    manifest = json.loads((artifact / "manifest.json").read_text())
    manifest["source"]["signature_status"] = "NotSigned"
    (artifact / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="provenance"):
        notepad_artifact.load_artifact(artifact)


def test_unknown_files_and_escape_are_rejected(artifact):
    manifest = json.loads((artifact / "manifest.json").read_text())
    manifest["files"].append({"path": "..\\other.exe", "sha256": "0" * 64})
    (artifact / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="file list"):
        notepad_artifact.load_artifact(artifact)


def test_guest_result_must_match_owned_id_and_pinned_version(artifact, tmp_path):
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    session = SimpleNamespace(sandbox_id="owned", share=lambda *_: None)

    def execute(*_, **kwargs):
        assert kwargs["system"] is True
        request = json.loads((exchange / "notepad-request.json").read_text())
        (exchange / "notepad-deployment.json").write_text(json.dumps({"status": "installed", "version": "9.9.9.9", "exe_sha256": "0" * 64, **request}))

    session.exec = execute
    with pytest.raises(SandboxFailure):
        notepad_artifact.provision_notepad(session, artifact, exchange)


def test_version_conflict_is_not_replaced_or_reported_as_success(artifact, tmp_path):
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    session = SimpleNamespace(sandbox_id="owned", share=lambda *_: None)

    def execute(*_, **__):
        (exchange / "notepad-deployment.json").write_text(json.dumps({"status": "blocked", "code": "installed_notepad_version_conflict", "stage": "verify_deployment"}))

    session.exec = execute
    with pytest.raises(SandboxFailure) as error:
        notepad_artifact.provision_notepad(session, artifact, exchange)
    assert error.value.evidence["code"] == "installed_notepad_version_conflict"
    assert error.value.evidence["details"]["operation"] == "verify_deployment"
