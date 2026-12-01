# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "bootstrap-notepad.ps1"


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell parser required")
@pytest.mark.parametrize("script", [SCRIPT, SCRIPT.with_name("bootstrap-edge.ps1"), SCRIPT.with_name("bootstrap-chrome.ps1"), SCRIPT.with_name("bootstrap-chrome-user.ps1")])
def test_bootstrap_powershell_syntax(script):
    command = (
        "$tokens=$null; $errors=$null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{script}',[ref]$tokens,[ref]$errors) | Out-Null; "
        "if ($errors.Count) { $errors | ForEach-Object { $_.Message }; exit 1 }"
    )
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name != "nt" or os.environ.get("USERPROFILE", "").casefold() == r"c:\users\wdagutilityaccount", reason="Host-only rejection test")
def test_bootstrap_rejects_host_before_preparation():
    result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False)
    assert result.returncode != 0
    assert "restricted to the Sandbox guest" in result.stderr
