# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

from cli_evidence import project
from fsq_evidence import export_run_evidence


def test_run_id_is_bounded_without_exporting_goal_or_auth():
    record = {"schema_version": "fsq.machine/v1", "type": "result", "operation": "quick-test.run", "status": "success", "result": {"run_id": "run-123", "goal": "SECRET"}}
    parsed = project(json.dumps(record))
    assert parsed["run_id"] == "run-123" and "SECRET" not in json.dumps(parsed)
    record["result"]["run_id"] = "..\\private"
    assert "run_id" not in project(json.dumps(record))


def test_no_run_id_does_not_invent_evidence(tmp_path):
    result = export_run_evidence("python.exe", None, tmp_path, tmp_path)
    assert result["status"] == "not_available" and result["files"] == []


def test_export_uses_public_cli_and_guest_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    exchange = tmp_path / "exchange"
    exchange.mkdir()
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        assert kwargs["cwd"] == workspace
        target = Path(command[-1])
        if command[-3] == "html":
            target.write_text("<html>step screenshots</html>")
        else:
            with zipfile.ZipFile(target, "w") as archive:
                archive.writestr("metadata.json", "{}")
        return SimpleNamespace(returncode=0, wait=lambda **_: 0)

    monkeypatch.setattr("fsq_evidence.subprocess.Popen", execute)
    result = export_run_evidence("python.exe", "run-123", workspace, exchange)
    assert result["status"] == "exported" and len(result["files"]) == 2
    assert all(command[6:9] == ["runs", "export", "run-123"] for command in commands)


def test_export_error_is_not_success_or_raw_error_text(tmp_path, monkeypatch):
    monkeypatch.setattr("fsq_evidence.subprocess.Popen", lambda *args, **kwargs: SimpleNamespace(returncode=5, wait=lambda **_: 5, stdout="SECRET", stderr="SECRET"))
    result = export_run_evidence("python.exe", "run-123", tmp_path, tmp_path)
    assert result["status"] == "failed" and result["errors"]
    assert "SECRET" not in json.dumps(result)


def test_export_timeout_does_not_kill_unverified_pid_or_launch_another_export(tmp_path, monkeypatch):
    import subprocess

    calls = []

    def launch(*args, **kwargs):
        calls.append(args)

        def wait(**kwargs):
            raise subprocess.TimeoutExpired("guest CLI", 180)

        return SimpleNamespace(wait=wait)

    monkeypatch.setattr("fsq_evidence.subprocess.Popen", launch)
    result = export_run_evidence("python.exe", "run-123", tmp_path, tmp_path)
    assert result["status"] == "failed"
    assert result["errors"][0]["code"] == "TimeoutExpired"
    assert len(calls) == 1
