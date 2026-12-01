# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import hashlib
import json
from types import SimpleNamespace

import chrome_artifact
import pytest
from diagnostics import SandboxFailure


@pytest.fixture
def artifact(tmp_path, monkeypatch):
    monkeypatch.setattr(chrome_artifact, "EVAL_ROOT", tmp_path)
    directory = tmp_path / "apps" / "chrome" / "1.2.3.4"
    directory.mkdir(parents=True)
    (directory / "GoogleChromeEnterprise64.msi").write_bytes(b"fixture")
    manifest = {
        "application": "chrome",
        "variant": "google-chrome-enterprise-msi",
        "version": "1.2.3.4",
        "installer": "GoogleChromeEnterprise64.msi",
        "sha256": hashlib.sha256(b"fixture").hexdigest(),
        "source": {"publisher": "Google LLC", "signature_status": "Valid"},
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def test_chrome_artifact_hash_is_checked(artifact):
    assert chrome_artifact.load_chrome_artifact(artifact)["version"] == "1.2.3.4"
    (artifact / "GoogleChromeEnterprise64.msi").write_bytes(b"changed")
    with pytest.raises(ValueError, match="identity"):
        chrome_artifact.load_chrome_artifact(artifact)


def test_chrome_actual_version_is_required(artifact, tmp_path):
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    session = SimpleNamespace(sandbox_id="owned", share=lambda *_: None)

    def execute(*_, **kwargs):
        assert kwargs["system"]
        assert kwargs["timeout"] == 600
        request = json.loads((exchange / "chrome-request.json").read_text())
        result = {"status": "installed", "version": "9.9.9.9", "installer_sha256": "a" * 64, **request}
        (exchange / "chrome-deployment.json").write_text(json.dumps(result))

    session.exec = execute
    with pytest.raises(SandboxFailure):
        chrome_artifact.provision_chrome(session, artifact, exchange)
