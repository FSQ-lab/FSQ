# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Verified official Chrome MSI, installed only through an owned guest endpoint."""

from __future__ import annotations

import hashlib
import json
import re

from diagnostics import SandboxFailure
from output_layout import read_json, write_json
from wsb_driver import EVAL_ROOT


def load_chrome_artifact(directory):
    directory = directory.resolve(strict=True)
    if not directory.is_relative_to(EVAL_ROOT / "apps" / "chrome"):
        raise ValueError("Chrome artifacts must be under eval/windows-eval/apps/chrome")
    manifest = read_json(directory / "manifest.json")
    if manifest["application"] != "chrome" or manifest["variant"] != "google-chrome-enterprise-msi" or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", manifest["version"]):
        raise ValueError("Invalid Chrome artifact")
    if manifest["installer"] != "GoogleChromeEnterprise64.msi" or manifest["source"]["publisher"] != "Google LLC" or manifest["source"]["signature_status"] != "Valid":
        raise ValueError("Verified official Google installer provenance required")
    installer = directory / manifest["installer"]
    if installer.is_symlink() or not installer.resolve(strict=True).is_relative_to(directory) or hashlib.sha256(installer.read_bytes()).hexdigest() != manifest["sha256"]:
        raise ValueError("Chrome installer identity mismatch")
    return manifest


def provision_chrome(session, artifact, exchange):
    manifest = load_chrome_artifact(artifact)
    request = {"sandbox_id": session.sandbox_id, "manifest_sha256": hashlib.sha256((artifact / "manifest.json").read_bytes()).hexdigest()}
    write_json(exchange / "chrome-request.json", request)
    session.share(artifact, r"C:\waa_chrome")
    try:
        session.exec("powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\waa_eval\\bootstrap-chrome.ps1", working_directory=r"C:\waa_exchange", system=True, timeout=600)
    except SandboxFailure:
        if not (exchange / "chrome-deployment.json").is_file():
            raise
    result = json.loads((exchange / "chrome-deployment.json").read_text(encoding="utf-8-sig"))
    if result["status"] not in {"installed", "reused"}:
        raise SandboxFailure("chrome.provision", result["code"], "Inspect the pinned MSI, guest installation and actual executable version.", hresult=result.get("hresult"))
    if (
        result["version"] != manifest["version"]
        or result["sandbox_id"] != session.sandbox_id
        or result["manifest_sha256"] != request["manifest_sha256"]
        or result["installer_sha256"] != manifest["sha256"]
    ):
        raise SandboxFailure("chrome.provision", "chrome_identity_mismatch", "Verify the actual guest browser and pinned installer identities.")
    return result
