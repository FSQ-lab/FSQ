# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Export public FSQ Run evidence before disposable guest teardown."""

from __future__ import annotations

import hashlib
import re
import subprocess
import zipfile


def export_run_evidence(python, run_id, workspace, exchange):
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", run_id):
        return {"status": "not_available", "reason": "no_valid_run_id", "files": []}
    if not workspace.is_dir():
        return {"status": "failed", "reason": "guest_run_workspace_missing", "files": []}
    files = []
    errors = []
    for kind, name in (("html", "fsq-report.html"), ("bundle", "fsq-evidence.zip")):
        target = exchange / name
        command = [python, "-m", "fsq_agent.cli", "--output", "json", "--non-interactive", "runs", "export", run_id, "--format", kind, "--output", str(target)]
        try:
            result = subprocess.Popen(command, cwd=workspace, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # On timeout the guest controller, not subprocess.run(), performs
            # ownership/image/creation-verified cleanup and stops the app session.
            result.wait(timeout=180)
        except subprocess.TimeoutExpired as error:
            errors.append({"format": kind, "code": type(error).__name__})
            break
        except OSError as error:
            errors.append({"format": kind, "code": type(error).__name__})
            continue
        if result.returncode or not target.is_file() or not target.stat().st_size:
            errors.append({"format": kind, "code": "export_failed", "exit_code": result.returncode})
            continue
        if kind == "bundle" and not zipfile.is_zipfile(target):
            errors.append({"format": kind, "code": "invalid_bundle"})
            continue
        files.append({"kind": kind, "path": name, "sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "bytes": target.stat().st_size})
    return {"status": "exported" if len(files) == 2 else "partial" if files else "failed", "run_id": run_id, "files": files, "errors": errors}
