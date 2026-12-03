# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest-user Calculator deployment and real-window readiness before any case."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from calculator_artifact import FAMILY_NAME, GUEST_ARTIFACT, PACKAGE_NAME, PUBLISHER, load_calculator_artifact, verify_signatures, version_tuple
from native_rules import require_guest
from output_layout import write_json
from session_reset import GuestProcesses, ResetFailure, check_ancestors
from waa_eval import sha256

TITLE_RE = r".*(?:Calculator|计算器).*"


def _literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _powershell(operation, script):
    require_guest()
    wrapped = "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; try { " + script + " } catch { [Console]::Error.WriteLine($_.Exception.HResult); exit 1 }"
    encoded = base64.b64encode(wrapped.encode("utf-16-le")).decode("ascii")
    executable = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    result = subprocess.run([str(executable), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], capture_output=True, text=True, encoding="utf-8-sig", timeout=180, check=False)
    if result.returncode:
        details = {"operation": operation, "exit_code": result.returncode}
        if result.stderr.strip().lstrip("-").isdigit():
            details["hresult"] = int(result.stderr.strip())
        raise ResetFailure("calculator_user_deployment_failed", details=details)
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise ResetFailure("calculator_deployment_response_invalid", details={"operation": operation}) from None


def _registration(*, all_users=False):
    scope = " -AllUsers" if all_users else ""
    result = _powershell(
        "query_all_users" if all_users else "query_current_user",
        f"$p=@(Get-AppxPackage -Name {PACKAGE_NAME}{scope} | Select-Object PackageFamilyName,InstallLocation,@{{Name='Version';Expression={{[string]$_.Version}}}}); "
        "ConvertTo-Json -Compress -Depth 4 -InputObject @{packages=$p;protocol=(Test-Path -LiteralPath 'Registry::HKEY_CLASSES_ROOT\\ms-calculator')}",
    )
    if not isinstance(result, dict) or not isinstance(result.get("packages"), list):
        raise ResetFailure("calculator_registration_response_invalid")
    for package in result["packages"]:
        if not isinstance(package, dict) or package.get("PackageFamilyName") != FAMILY_NAME:
            raise ResetFailure("calculator_registered_identity_unverified")
        version_tuple(package.get("Version"))
        directory = Path(package["InstallLocation"])
        root = Path(os.environ["ProgramFiles"]) / "WindowsApps"
        if not directory.is_absolute() or directory == root or not directory.is_relative_to(root) or ".." in directory.parts:
            raise ResetFailure("calculator_registered_path_unverified")
        check_ancestors(directory / "AppxManifest.xml")
    return result


def _register(package):
    manifest = Path(package["InstallLocation"]) / "AppxManifest.xml"
    identity = ET.parse(manifest).find("{*}Identity")
    if identity is None or identity.get("Name") != PACKAGE_NAME or identity.get("Publisher") != PUBLISHER or identity.get("Version") != package["Version"]:
        raise ResetFailure("calculator_existing_manifest_unverified")
    _powershell("register_current_user", "Add-AppxPackage -DisableDevelopmentMode -Register " + _literal(manifest) + "; ConvertTo-Json -InputObject @{registered=$true}")


def _install(manifest_hash):
    manifest = load_calculator_artifact(GUEST_ARTIFACT, guest=True, expected_manifest_sha256=manifest_hash)
    with tempfile.TemporaryDirectory(prefix="waa_calculator_packages_") as temporary:
        local = {}
        for index, item in enumerate(manifest["files"]):
            source = GUEST_ARTIFACT / item["path"]
            destination = Path(temporary) / (str(index) + "-" + source.name)
            shutil.copyfile(source, destination)
            if sha256(destination) != item["sha256"]:
                raise ResetFailure("calculator_local_package_identity_changed")
            local[item["path"]] = destination
        verify_signatures(list(local.values()))
        command = "Add-AppxPackage -Path " + _literal(local[manifest["main"]])
        if manifest["dependencies"]:
            command += " -DependencyPath @(" + ",".join(_literal(local[name]) for name in manifest["dependencies"]) + ")"
        _powershell("install_current_user", command + "; ConvertTo-Json -InputObject @{installed=$true}")
    return {"version": manifest["version"], "manifest_sha256": manifest_hash, "microsoft_signatures_verified": True}


def _windows(processes):
    require_guest()
    from pywinauto import Desktop

    # UWP may use a shared frame-host PID. Window eligibility is independent
    # of the exact-PID checks that retain authority over process cleanup.
    records = processes.records()
    if not any(Path(item["image"]).name.casefold() in {"calculator.exe", "calculatorapp.exe"} for item in records):
        return []
    return [
        {"hwnd": int(window.handle), "pid": window.process_id(), "title": window.window_text(), "backend": "uia"}
        for window in Desktop(backend="uia").windows(title_re=TITLE_RE, control_type="Window", visible_only=True, enabled_only=True)
    ]


def _probe(processes):
    if _windows(processes):
        raise ResetFailure("calculator_readiness_preexisting_window")
    launcher = Path(os.environ["SystemRoot"]) / "System32" / "calc.exe"
    subprocess.Popen([str(launcher)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while True:
        windows = _windows(processes)
        if len(windows) == 1:
            return windows[0]
        if len(windows) > 1:
            raise ResetFailure("calculator_readiness_window_ambiguous")
        if time.monotonic() >= deadline:
            raise ResetFailure("calculator_readiness_window_missing")
        time.sleep(0.25)


def prepare_calculator(spec, exchange):
    """Close only fresh, verified probe processes; never calculate or write answers."""
    require_guest()
    record = {"status": "blocked", "code": "calculator_preparation_incomplete", "cleanup": "not_attempted"}
    processes = None
    try:
        processes = GuestProcesses("windows_calc")
        requested = None
        if spec.get("calculator_artifact_manifest_sha256"):
            requested = load_calculator_artifact(GUEST_ARTIFACT, guest=True, expected_manifest_sha256=spec["calculator_artifact_manifest_sha256"])
        current = _registration()
        if len(current["packages"]) > 1:
            raise ResetFailure("calculator_current_registration_ambiguous")
        if current["packages"]:
            if requested and current["packages"][0]["Version"] != requested["version"]:
                raise ResetFailure("calculator_existing_version_differs_from_artifact")
            record["action"] = "reused"
            if not current.get("protocol"):
                _register(current["packages"][0])
                record["action"] = "registered"
        elif spec.get("calculator_artifact_manifest_sha256"):
            record["artifact"] = _install(spec["calculator_artifact_manifest_sha256"])
            record["action"] = "installed"
        else:
            available = _registration(all_users=True)["packages"]
            if not available:
                raise ResetFailure(
                    "calculator_install_artifact_required",
                    details={"action": "Use --download-calculator or --calculator-artifact with verified official packages; no case/model was started."},
                )
            newest = max(available, key=lambda package: version_tuple(package["Version"]))
            if sum(package["Version"] == newest["Version"] for package in available) != 1:
                raise ResetFailure("calculator_existing_package_ambiguous")
            _register(newest)
            record["action"] = "registered"
        current = _registration()
        if len(current["packages"]) != 1 or not current.get("protocol"):
            raise ResetFailure("calculator_registration_not_ready")
        record["package"] = current["packages"][0]
        if record.get("artifact") and record["package"]["Version"] != record["artifact"]["version"]:
            raise ResetFailure("calculator_installed_version_mismatch")
        # Installation changes the exact allowed executable paths. Re-check the
        # empty application boundary before launching the disposable readiness probe.
        processes = GuestProcesses("windows_calc")
        record["window"] = _probe(processes)
        record.update(status="ready", code="calculator_ready")
        return record
    except (ResetFailure, OSError, ValueError, ET.ParseError, ImportError, subprocess.TimeoutExpired) as error:
        record.update(code=str(error) if isinstance(error, ResetFailure) else "calculator_preparation_failed", exception=type(error).__name__)
        if isinstance(error, ResetFailure):
            record["details"] = error.details
        raise ResetFailure(record["code"], details={"report": "calculator-preparation.json", **record.get("details", {})}) from None
    finally:
        try:
            if processes is not None:
                record["stopped_processes"] = processes.close()
                record["cleanup"] = "closed_verified_probe_processes"
        except Exception as error:
            record.update(status="blocked", code="calculator_probe_cleanup_failed", cleanup="failed", cleanup_exception=type(error).__name__)
            raise ResetFailure(record["code"]) from None
        finally:
            write_json(exchange / "calculator-preparation.json", record)
