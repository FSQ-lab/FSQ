# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import base64
import io
import json
from types import SimpleNamespace
from unittest import mock
from zipfile import ZipFile

import pytest

import calculator_artifact as artifact
from diagnostics import SandboxFailure
from output_layout import write_json


@pytest.fixture(autouse=True)
def no_live_commands(monkeypatch):
    monkeypatch.setattr(artifact.subprocess, "run", mock.Mock(side_effect=AssertionError("No live package commands")))


def appx_bytes(name, *, version="1.2.3.4", architecture="x64", framework=False, dependencies=(), publisher=artifact.PUBLISHER):
    dependencies_xml = "".join(f'<PackageDependency Name="{dep}" MinVersion="{minimum}"/>' for dep, minimum in dependencies)
    manifest = (
        '<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">'
        f'<Identity Name="{name}" Publisher="{publisher}" Version="{version}" ProcessorArchitecture="{architecture}"/>'
        f"<Properties><Framework>{str(framework).lower()}</Framework></Properties><Dependencies>{dependencies_xml}</Dependencies></Package>"
    )
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("AppxManifest.xml", manifest)
    return output.getvalue()


@pytest.fixture
def packages(tmp_path, monkeypatch):
    monkeypatch.setattr(artifact, "EVAL_ROOT", tmp_path)
    directory = tmp_path / ".cache" / "calculator" / "fixture"
    directory.mkdir(parents=True)
    (directory / "Calculator.msix").write_bytes(appx_bytes(artifact.PACKAGE_NAME, dependencies=[("Microsoft.Framework", "1.0.0.0")]))
    (directory / "Framework.appx").write_bytes(appx_bytes("Microsoft.Framework", framework=True))
    return directory


def test_dependency_closure_and_pinned_bytes_are_verified(packages):
    manifest = artifact.select_packages(packages)
    assert manifest["main"] == "Calculator.msix"
    assert manifest["dependencies"] == ["Framework.appx"]
    assert manifest["files"][0]["identity"]["framework"] is True
    (packages / "Unrelated.appx").write_bytes(appx_bytes("Microsoft.OtherApp"))
    assert artifact.select_packages(packages) == manifest
    write_json(packages / "manifest.json", manifest)
    assert artifact.load_calculator_artifact(packages) == manifest
    (packages / "Framework.appx").write_bytes(appx_bytes("Microsoft.Framework", version="9.0.0.0", framework=True))
    with pytest.raises(ValueError, match="identity changed"):
        artifact.load_calculator_artifact(packages)


@pytest.mark.parametrize("change", ["missing", "old_version", "wrong_architecture", "publisher", "not_framework", "cycle", "duplicate"])
def test_invalid_or_incomplete_dependencies_are_not_installed(packages, change):
    directory = packages / "invalid"
    directory.mkdir()
    (directory / "Calculator.msix").write_bytes((packages / "Calculator.msix").read_bytes())
    framework = directory / "Framework.appx"
    if change != "missing":
        options = {"framework": True}
        if change == "old_version":
            options["version"] = "0.1.0.0"
        elif change == "wrong_architecture":
            options["architecture"] = "arm64"
        elif change == "publisher":
            options["publisher"] = "CN=Not Microsoft"
        elif change == "not_framework":
            options["framework"] = False
        elif change == "cycle":
            options["dependencies"] = [("Microsoft.Framework", "0.0.0.0")]
        framework.write_bytes(appx_bytes("Microsoft.Framework", **options))
        if change == "duplicate":
            (directory / "Duplicate.appx").write_bytes(framework.read_bytes())
    with pytest.raises(ValueError):
        artifact.select_packages(directory)


def test_bundle_uses_actual_x64_application_dependencies(packages):
    (packages / "Calculator.msix").unlink()
    manifest = (
        '<Bundle xmlns="http://schemas.microsoft.com/appx/2013/bundle">'
        f'<Identity Name="{artifact.PACKAGE_NAME}" Publisher="{artifact.PUBLISHER}" Version="1.2.3.4"/>'
        '<Packages><Package Type="application" Architecture="x64" FileName="x64.appx"/>'
        '<Package Type="application" Architecture="arm64" FileName="arm64.appx"/></Packages></Bundle>'
    )
    with ZipFile(packages / "Calculator.msixbundle", "w") as archive:
        archive.writestr("AppxMetadata/AppxBundleManifest.xml", manifest)
        archive.writestr("x64.appx", appx_bytes(artifact.PACKAGE_NAME, dependencies=[("Microsoft.Framework", "1.0.0.0")]))
    selected = artifact.select_packages(packages)
    assert selected["main"] == "Calculator.msixbundle"
    assert selected["dependencies"] == ["Framework.appx"]


@pytest.mark.parametrize("status,subject", [("NotSigned", artifact.PUBLISHER), ("Valid", "CN=Unrelated Publisher")])
def test_every_selected_package_requires_valid_microsoft_signature(packages, monkeypatch, status, subject):
    monkeypatch.setattr(artifact.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps([{"status": status, "subject": subject}])))
    with pytest.raises(ValueError, match="Microsoft signatures"):
        artifact.verify_signatures([packages / "Calculator.msix"])


def test_signature_command_only_reads_literal_files(packages, monkeypatch):
    calls = []

    def run(command, **kwargs):
        script = base64.b64decode(command[-1]).decode("utf-16-le")
        calls.append(script)
        assert "Get-AuthenticodeSignature -LiteralPath" in script
        assert "Add-AppxPackage" not in script
        return SimpleNamespace(returncode=0, stdout=json.dumps([{"status": "Valid", "subject": artifact.PUBLISHER}]))

    monkeypatch.setattr(artifact.subprocess, "run", run)
    artifact.verify_signatures([packages / "Calculator.msix"])
    assert len(calls) == 1


@pytest.mark.parametrize("accept", [False, True])
def test_official_download_is_explicit_download_only(tmp_path, monkeypatch, accept):
    monkeypatch.setattr(artifact, "EVAL_ROOT", tmp_path)
    monkeypatch.setenv("USERNAME", "host")
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert command[:7] == ["winget.exe", "download", "--id", artifact.PRODUCT_ID, "--exact", "--source", "msstore"]
        assert "--disable-interactivity" in command
        assert "--skip-license" not in command and "--accept-source-agreements" not in command
        assert ("--accept-package-agreements" in command) == accept
        directory = artifact.Path(command[command.index("--download-directory") + 1])
        (directory / "Calculator.msix").write_bytes(appx_bytes(artifact.PACKAGE_NAME))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(artifact.subprocess, "run", run)
    monkeypatch.setattr(artifact, "verify_signatures", lambda paths: None)
    directory = artifact.download_calculator_artifact(accept_package_agreements=accept)
    assert artifact.load_calculator_artifact(directory)["version"] == "1.2.3.4"
    assert len(commands) == 1


def test_download_authentication_failure_never_uses_an_alternate_source(tmp_path, monkeypatch):
    monkeypatch.setattr(artifact, "EVAL_ROOT", tmp_path)
    monkeypatch.setenv("USERNAME", "host")
    run = mock.Mock(return_value=SimpleNamespace(returncode=5, stdout=b"PRIVATE_AUTH_DATA", stderr=b"PRIVATE_AUTH_DATA"))
    monkeypatch.setattr(artifact.subprocess, "run", run)
    with pytest.raises(SandboxFailure) as caught:
        artifact.download_calculator_artifact()
    assert "PRIVATE_AUTH_DATA" not in str(caught.value)
    assert run.call_count == 1
    assert not list(tmp_path.rglob("manifest.json"))


def test_guest_download_is_rejected_before_any_command(monkeypatch):
    monkeypatch.setenv("USERNAME", "WDAGUtilityAccount")
    with pytest.raises(ValueError, match="host-only"):
        artifact.download_calculator_artifact()


@pytest.mark.parametrize("exit_code,expected", [(0x8A150041, "package_agreements_required"), (0x8A150085, "offline_license_privilege_required")])
def test_official_permission_failures_are_distinct_and_never_publish_an_artifact(tmp_path, monkeypatch, exit_code, expected):
    monkeypatch.setattr(artifact, "EVAL_ROOT", tmp_path)
    monkeypatch.setenv("USERNAME", "host")
    command = mock.Mock(return_value=SimpleNamespace(returncode=exit_code))
    monkeypatch.setattr(artifact.subprocess, "run", command)
    with pytest.raises(SandboxFailure) as caught:
        artifact.download_calculator_artifact(accept_package_agreements=True)
    assert caught.value.evidence["code"] == expected
    assert command.call_count == 1
    assert not list(tmp_path.rglob("manifest.json"))


def test_manifest_pin_is_required_to_match(packages):
    write_json(packages / "manifest.json", artifact.select_packages(packages))
    with pytest.raises(ValueError, match="manifest identity changed"):
        artifact.load_calculator_artifact(packages, expected_manifest_sha256="0" * 64)


def test_retained_and_normal_hosts_share_read_only_with_the_same_manifest_pin(packages):
    write_json(packages / "manifest.json", artifact.select_packages(packages))
    calls = []
    session = SimpleNamespace(share=lambda path, guest, **kwargs: calls.append((path, guest, kwargs)))
    pin = artifact.share_calculator_artifact(session, packages)
    assert pin == artifact.sha256(packages / "manifest.json")
    assert calls == [(packages, str(artifact.GUEST_ARTIFACT), {"writable": False})]
