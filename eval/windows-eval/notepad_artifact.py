# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Pinned official Notepad files and guest-only, missing-application deployment."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from diagnostics import SandboxFailure, error_evidence
from output_layout import create_run_directory
from wsb_driver import EVAL_ROOT, SandboxSession

DEFAULT_ARTIFACT = EVAL_ROOT / "apps" / "notepad" / "10.0.26100.8457"
ALLOWED_FILES = {"notepad.exe", r"en-US\notepad.exe.mui", r"zh-CN\notepad.exe.mui"}


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_artifact(directory):
    directory = directory.resolve(strict=True)
    if not directory.is_relative_to(EVAL_ROOT / "apps" / "notepad"):
        raise ValueError("Notepad artifacts must be under eval/windows-eval/apps/notepad")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8-sig"))
    if manifest["application"] != "notepad" or manifest["variant"] != "windows-win32" or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", manifest["version"]):
        raise ValueError("Invalid pinned Notepad application/version")
    source = manifest["source"]
    if source["kind"] != "installed_windows_component" or source["publisher"] != "Microsoft Windows" or source["signature_status"] != "Valid":
        raise ValueError("Official Microsoft Windows provenance is required")
    paths = [item["path"] for item in manifest["files"]]
    if "notepad.exe" not in paths or len(set(paths)) != len(paths) or not set(paths) <= ALLOWED_FILES:
        raise ValueError("Invalid Notepad artifact file list")
    for item in manifest["files"]:
        path = directory / item["path"]
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(directory) or not re.fullmatch("[0-9a-f]{64}", item["sha256"]) or file_hash(path) != item["sha256"]:
            raise ValueError("Pinned Notepad artifact file identity mismatch")
    return manifest


def provision_notepad(session, artifact, exchange):
    manifest = load_artifact(artifact)
    request = {"sandbox_id": session.sandbox_id, "manifest_sha256": file_hash(artifact / "manifest.json")}
    (exchange / "notepad-request.json").write_text(json.dumps(request), encoding="utf-8")
    session.share(artifact, r"C:\waa_notepad")
    command = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\waa_eval\\bootstrap-notepad.ps1"
    try:
        session.exec(command, working_directory=r"C:\waa_exchange", system=True)
    except SandboxFailure:
        if not (exchange / "notepad-deployment.json").is_file():
            raise
    result = json.loads((exchange / "notepad-deployment.json").read_text(encoding="utf-8-sig"))
    if result["status"] not in {"installed", "reused"}:
        details = {key: result[key] for key in ("file", "exception_type", "hresult", "category") if key in result}
        if "stage" in result:
            details["operation"] = result["stage"]
        raise SandboxFailure("notepad.provision", result["code"], "Check the artifact version and guest preparation report; an existing version is never silently replaced.", **details)
    expected_hash = next(item["sha256"] for item in manifest["files"] if item["path"] == "notepad.exe")
    if result["version"] != manifest["version"] or result["exe_sha256"] != expected_hash or result["sandbox_id"] != session.sandbox_id or result["manifest_sha256"] != request["manifest_sha256"]:
        raise SandboxFailure("notepad.provision", "deployment_identity_mismatch", "Verify the owned guest and pinned artifact identities.")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, default=DEFAULT_ARTIFACT)
    args = parser.parse_args()
    load_artifact(args.artifact)
    exchange = create_run_directory(EVAL_ROOT / "output", "provisioning", "notepad")
    session = SandboxSession()
    report = {"artifact": str(args.artifact), "sandbox_id": session.sandbox_id}
    try:
        with session:
            session.share(exchange, r"C:\waa_exchange", writable=True)
            session.share(EVAL_ROOT, r"C:\waa_eval")
            report["first"] = provision_notepad(session, args.artifact, exchange)
            report["second"] = provision_notepad(session, args.artifact, exchange)
        report["cleanup"] = session.cleanup
        (exchange / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps({"status": "provisioned", **report, "evidence": str(exchange)}))
        return 0
    except Exception as error:
        report.update({"error": error_evidence(error, "notepad.provision"), "cleanup": session.cleanup})
        (exchange / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps({"status": "blocked", **report, "evidence": str(exchange)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
