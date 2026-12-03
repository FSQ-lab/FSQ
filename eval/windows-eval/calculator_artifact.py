# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Official, explicitly downloaded Calculator packages; never host installation."""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from diagnostics import SandboxFailure, error_evidence
from output_layout import read_json, write_json
from waa_eval import sha256
from wsb_driver import EVAL_ROOT

PRODUCT_ID = "9WZDNCRFHVN5"
PACKAGE_NAME = "Microsoft.WindowsCalculator"
FAMILY_NAME = PACKAGE_NAME + "_8wekyb3d8bbwe"
PUBLISHER = "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"
GUEST_ARTIFACT = Path(r"C:\waa_calculator")
EXTENSIONS = {".appx", ".msix", ".appxbundle", ".msixbundle"}


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", value):
        raise ValueError("Invalid Calculator package version")
    return tuple(map(int, value.split(".")))


def _xml(archive, name):
    try:
        if archive.getinfo(name).file_size > 1024 * 1024:
            raise ValueError("Package manifest exceeds size limit")
        return ET.fromstring(archive.read(name))
    except (KeyError, ET.ParseError):
        raise ValueError("Invalid Calculator package manifest") from None


def _identity(manifest):
    identity = manifest.find("{*}Identity")
    if identity is None or identity.get("Publisher") != PUBLISHER:
        raise ValueError("Microsoft package publisher identity required")
    version_tuple(identity.get("Version"))
    dependencies = []
    for dependency in manifest.findall("./{*}Dependencies/{*}PackageDependency"):
        version = dependency.get("MinVersion", "0.0.0.0")
        version_tuple(version)
        if not dependency.get("Name") or dependency.get("Publisher", PUBLISHER) != PUBLISHER:
            raise ValueError("Unverified package dependency identity")
        dependencies.append({"name": dependency.get("Name"), "publisher": PUBLISHER, "min_version": version})
    return {
        "name": identity.get("Name"),
        "publisher": PUBLISHER,
        "version": identity.get("Version"),
        "architecture": identity.get("ProcessorArchitecture", "neutral").lower(),
        "framework": (manifest.findtext("./{*}Properties/{*}Framework") or "false").strip().lower() == "true",
        "dependencies": dependencies,
    }


def package_identity(path):
    if path.stat().st_size > 512 * 1024 * 1024:
        raise ValueError("Calculator package exceeds size limit")
    with zipfile.ZipFile(path) as archive:
        if path.suffix.lower() in {".appx", ".msix"}:
            return _identity(_xml(archive, "AppxManifest.xml"))
        bundle = _xml(archive, "AppxMetadata/AppxBundleManifest.xml")
        bundle_identity = _identity(bundle)
        choices = [item for item in bundle.findall("./{*}Packages/{*}Package") if item.get("Type") == "application" and item.get("Architecture") in {"x64", "neutral"}]
        preferred = [item for item in choices if item.get("Architecture") == "x64"] or choices
        if not preferred:
            return None
        if len(preferred) != 1:
            raise ValueError("Ambiguous Calculator bundle architecture")
        name = preferred[0].get("FileName", "")
        if not name or Path(name).is_absolute() or Path(name).drive or ".." in Path(name).parts:
            raise ValueError("Unsafe bundled package")
        try:
            if archive.getinfo(name).file_size > 512 * 1024 * 1024:
                raise ValueError("Bundled package exceeds size limit")
        except KeyError:
            raise ValueError("Bundled package is missing") from None
        with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
            identity = _identity(_xml(inner, "AppxManifest.xml"))
        if any(identity[key] != bundle_identity[key] for key in ("name", "publisher", "version")):
            raise ValueError("Bundle and application identity differ")
        return identity


def _checked_file(directory, path):
    for ancestor in [path, *path.parents]:
        if ancestor.is_symlink() or ancestor.is_junction():
            raise ValueError("Calculator artifact links are forbidden")
        if ancestor == directory:
            break
    if not path.resolve(strict=True).is_relative_to(directory.resolve(strict=True)):
        raise ValueError("Calculator artifact escaped its directory")


def select_packages(directory):
    candidates = []
    for path in sorted(directory.rglob("*")):
        if path.suffix.lower() not in EXTENSIONS:
            continue
        _checked_file(directory, path)
        identity = package_identity(path)
        if identity and identity["architecture"] in {"x64", "neutral"}:
            candidates.append({"path": str(path.relative_to(directory)), "sha256": sha256(path), "bytes": path.stat().st_size, "identity": identity})
    selected = []
    visiting = set()
    chosen = {}

    def choose(name, minimum, *, main=False):
        if name in visiting:
            raise ValueError("Cyclic Calculator package dependencies")
        if name in chosen:
            if version_tuple(chosen[name]["identity"]["version"]) < version_tuple(minimum):
                raise ValueError("Conflicting Calculator dependency versions")
            return chosen[name]
        available = [item for item in candidates if item["identity"]["name"] == name and item["identity"]["framework"] != main and version_tuple(item["identity"]["version"]) >= version_tuple(minimum)]
        if not available:
            raise ValueError("Missing declared Calculator package dependency: " + name)

        def key(item):
            return (version_tuple(item["identity"]["version"]), item["identity"]["architecture"] == "x64")

        best = max(available, key=key)
        if sum(key(item) == key(best) for item in available) != 1:
            raise ValueError("Ambiguous Calculator package identity")
        visiting.add(name)
        for dependency in best["identity"]["dependencies"]:
            choose(dependency["name"], dependency["min_version"])
        visiting.remove(name)
        chosen[name] = best
        selected.append(best)
        return best

    main = choose(PACKAGE_NAME, "0.0.0.0", main=True)
    return {
        "schema_version": "waa.calculator-artifact/v1",
        "application": "windows_calc",
        "source": {"kind": "winget_msstore", "product_id": PRODUCT_ID},
        "version": main["identity"]["version"],
        "main": main["path"],
        "dependencies": [item["path"] for item in selected if item is not main],
        "files": selected,
    }


def load_calculator_artifact(directory, *, guest=False, expected_manifest_sha256=None):
    if guest:
        from native_rules import require_guest

        require_guest()
        if directory != GUEST_ARTIFACT or not isinstance(expected_manifest_sha256, str) or not re.fullmatch("[0-9a-f]{64}", expected_manifest_sha256):
            raise ValueError("Calculator guest artifact must use the fixed read-only mapping")
    else:
        root = EVAL_ROOT / ".cache" / "calculator"
        if not root.resolve().is_relative_to(EVAL_ROOT.resolve()) or directory == root or not directory.resolve(strict=True).is_relative_to(root.resolve()):
            raise ValueError("Calculator artifacts must be below eval/windows-eval/.cache/calculator")
    _checked_file(directory, directory / "manifest.json")
    if expected_manifest_sha256 is not None and sha256(directory / "manifest.json") != expected_manifest_sha256:
        raise ValueError("Calculator artifact manifest identity changed")
    manifest = read_json(directory / "manifest.json")
    if manifest != select_packages(directory):
        raise ValueError("Calculator artifact package identity changed")
    return manifest


def verify_signatures(paths):
    literals = ",".join("'" + str(path).replace("'", "''") + "'" for path in paths)
    script = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"ConvertTo-Json -Compress -InputObject @(@({literals}) | ForEach-Object {{ "
        "$s=Get-AuthenticodeSignature -LiteralPath $_; "
        "@{status=[string]$s.Status;subject=$s.SignerCertificate.Subject} })"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], capture_output=True, text=True, encoding="utf-8-sig", timeout=120, check=False)
    if result.returncode:
        raise ValueError("Calculator package signature verification failed")
    signatures = json.loads(result.stdout)
    if not isinstance(signatures, list) or len(signatures) != len(paths) or any(not isinstance(row, dict) or row.get("status") != "Valid" or row.get("subject") != PUBLISHER for row in signatures):
        raise ValueError("Valid Microsoft signatures required on all Calculator packages")


def share_calculator_artifact(session, directory):
    load_calculator_artifact(directory)
    manifest_hash = sha256(directory / "manifest.json")
    session.share(directory, str(GUEST_ARTIFACT), writable=False)
    return manifest_hash


def download_calculator_artifact(*, accept_package_agreements=False):
    if os.environ.get("USERNAME", "").casefold() == "wdagutilityaccount":
        raise ValueError("Calculator downloads are host-only; guest installation uses verified packages")
    directory = EVAL_ROOT / ".cache" / "calculator" / uuid.uuid4().hex
    if not directory.resolve().is_relative_to(EVAL_ROOT.resolve()):
        raise ValueError("Calculator download cache escaped the evaluation directory")
    for path in directory.parents:
        if path.is_symlink() or path.is_junction():
            raise ValueError("Calculator download cache links are forbidden")
        if path == EVAL_ROOT:
            break
    directory.mkdir(parents=True)
    command = ["winget.exe", "download", "--id", PRODUCT_ID, "--exact", "--source", "msstore", "--architecture", "x64", "--download-directory", str(directory), "--disable-interactivity"]
    if accept_package_agreements:
        command.append("--accept-package-agreements")
    try:
        result = subprocess.run(command, capture_output=True, timeout=600, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxFailure("calculator.download", type(error).__name__, "Use the official WinGet client and Microsoft Store access; no alternate source or automatic retry is used.") from None
    if result.returncode:
        code = result.returncode & 0xFFFFFFFF
        if code == 0x8A150041:
            raise SandboxFailure(
                "calculator.download",
                "package_agreements_required",
                "Review the official Calculator package agreements and explicitly authorize --accept-package-agreements before retrying.",
                exit_code=result.returncode,
            )
        if code == 0x8A150085:
            raise SandboxFailure(
                "calculator.download",
                "offline_license_privilege_required",
                "Ask an organization-authorized administrator to provide offline distribution authorization or a legitimately licensed official artifact. Partial downloads are not usable artifacts.",
                exit_code=result.returncode,
            )
        raise SandboxFailure(
            "calculator.download",
            "official_download_blocked",
            "Complete required Microsoft Store sign-in, source/package agreements or organizational licensing authorization, then explicitly retry. No license/permission bypass is used.",
            exit_code=result.returncode,
        )
    manifest = select_packages(directory)
    verify_signatures([directory / item["path"] for item in manifest["files"]])
    write_json(directory / "manifest.json", manifest)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", required=True, help="Explicitly download official packages only; never install on the host")
    parser.add_argument("--accept-package-agreements", action="store_true", help="Only after explicitly reviewing and accepting the Calculator package agreements")
    args = parser.parse_args()
    try:
        directory = download_calculator_artifact(accept_package_agreements=args.accept_package_agreements)
        print(json.dumps({"status": "downloaded", "artifact": str(directory), "version": load_calculator_artifact(directory)["version"]}))
        return 0
    except (SandboxFailure, OSError, ValueError, zipfile.BadZipFile, ET.ParseError) as error:
        print(json.dumps({"status": "blocked", "error": error_evidence(error, "calculator.download")}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
