# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Evaluation-owned Windows Sandbox lifecycle. No FSQ private imports."""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from diagnostics import SandboxFailure

EVAL_ROOT = Path(__file__).resolve().parent
CONFIG = "<Configuration><VGpu>Enable</VGpu><Networking>Enable</Networking><ClipboardRedirection>Disable</ClipboardRedirection><MemoryInMB>8192</MemoryInMB></Configuration>"


def contained_output(root: Path, output: Path) -> Path:
    root = root.resolve()
    output = output.resolve()
    if not output.is_relative_to(root) or output == root:
        raise ValueError("Outputs must be strictly inside eval/windows-eval")
    return output


def fsq_command(python: str, instruction: str, *, launch_args: list[str] | None = None) -> list[str]:
    command = [python, "-m", "fsq_agent.cli", "--output", "json", "--non-interactive", "quick-test", "run", "--platform", "windows", "--goal", instruction]
    if launch_args is not None:
        if not isinstance(launch_args, list) or any(not isinstance(token, str) or "\0" in token for token in launch_args):
            raise ValueError("Invalid Windows launch argument tokens")
        command.extend("--launch-arg=" + token for token in launch_args)
    return command


def wsb_run(args: list[str], *, timeout: float = 90) -> Any:
    stage = "wsb." + args[0]
    try:
        completed = subprocess.run(["wsb.exe", *args], capture_output=True, text=True, encoding="utf-8-sig", timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxFailure(stage, type(error).__name__, "Verify wsb.exe is on PATH and the Windows Sandbox service is available.", winerror=getattr(error, "winerror", None)) from None
    if completed.returncode:
        numeric = {}
        try:
            parsed = json.loads(completed.stdout)
            if isinstance(parsed, dict):
                numeric = {key: value for key, value in parsed.items() if key in {"ErrorCode", "Code", "HResult"} and isinstance(value, int)}
        except ValueError:
            pass
        raise SandboxFailure(
            stage,
            "wsb_command_failed",
            "Check Windows Sandbox service/feature, interactive session and wsb CLI permissions; inspect the numeric error code without exposing command output.",
            exit_code=completed.returncode,
            **numeric,
        )
    return completed


class SandboxSession:
    def __init__(self, *, run=wsb_run, progress=None, keep_open=False):
        self.run = run
        self.sandbox_id = str(uuid.uuid4())
        self.start_attempted = False
        self.connection = None
        self.created = False
        self.cleanup = "no_session_created"
        self.progress = progress or (lambda stage: None)
        self.keep_open = keep_open
        self.borrowed = False

    @classmethod
    def attach(cls, sandbox_id, *, run=wsb_run):
        try:
            sandbox_id = str(uuid.UUID(sandbox_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("A valid explicit retained Sandbox ID is required") from None
        listing = json.loads(run(["list", "--raw"], timeout=15).stdout)
        if not isinstance(listing, dict) or listing.get("WindowsSandboxEnvironments") != [{"Id": sandbox_id}]:
            raise SandboxFailure("wsb.attach", "retained_identity_unconfirmed", "Select the existing prepared Sandbox explicitly; no Sandbox was started or stopped.")
        session = cls(run=run, keep_open=True)
        session.sandbox_id = sandbox_id
        session.borrowed = True
        session.cleanup = "retained_borrowed_sandbox"
        return session

    def __enter__(self):
        if self.borrowed:
            raise RuntimeError("An attached Sandbox must not enter the creation path")
        self.progress("wsb.list")
        listing = json.loads(self.run(["list", "--raw"], timeout=15).stdout)
        if not isinstance(listing, dict) or listing.get("WindowsSandboxEnvironments") != []:
            raise SandboxFailure("wsb.list", "sandbox_slot_busy_or_unknown", "Close the preexisting Sandbox yourself; this runner will not stop unrelated IDs.")
        try:
            self.progress("wsb.start")
            self.start_attempted = True
            self.cleanup = "uncertain"
            started = json.loads(self.run(["start", "--id", self.sandbox_id, "--config", CONFIG, "--raw"]).stdout)
            if not isinstance(started, dict) or started.get("Id") != self.sandbox_id:
                raise SandboxFailure("wsb.start", "start_identity_unconfirmed", "Check the retained owned ID and WSB response schema; do not retry an uncertain session.")
            self.created = True
            self.progress("wsb.created")
            return self
        except BaseException as error:
            try:
                self.close()
            finally:
                if isinstance(error, SandboxFailure):
                    error.cleanup = self.cleanup
            raise

    def share(self, host: Path, guest: str, *, writable: bool = False):
        self.progress("wsb.share:" + guest)
        host = host.resolve(strict=True)
        if writable:
            contained_output(EVAL_ROOT, host)
        args = ["share", "--id", self.sandbox_id, "-f", str(host), "-s", guest]
        if writable:
            args.append("-w")
        self.run([*args, "--raw"], timeout=30)

    def connect(self):
        self.progress("wsb.connect")
        listing = json.loads(self.run(["list", "--raw"], timeout=15).stdout)
        environments = listing.get("WindowsSandboxEnvironments") if isinstance(listing, dict) else None
        if not isinstance(environments, list) or {item.get("Id") for item in environments} != {self.sandbox_id}:
            raise SandboxFailure("wsb.connect", "exclusive_session_unconfirmed", "Verify that only the owned Sandbox ID exists before connecting.")
        self.connection = subprocess.Popen(["wsb.exe", "connect", "--id", self.sandbox_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 90
        last_error = None
        while time.monotonic() < deadline:
            try:
                self.run(["exec", "--id", self.sandbox_id, "--run-as", "ExistingLogin", "--command", "cmd.exe /c exit 0", "--raw"], timeout=10)
            except SandboxFailure as error:
                if error.evidence["stage"] != "wsb.exec":
                    raise
                last_error = error.evidence
            else:
                self.progress("guest.login_ready")
                return
            if self.connection.poll() is not None and self.connection.returncode:
                raise SandboxFailure("wsb.connect", "sandbox_client_exited", "Check the owned client startup and interactive session.", exit_code=self.connection.returncode)
            time.sleep(0.25)
        raise SandboxFailure("wsb.connect", "guest_login_timeout", "Owned guest login was not ready within 90 seconds; inspect the bounded guest diagnostic.", last_error=last_error)

    def exec(self, command: str, *, working_directory: str, system: bool = False, timeout: float = 120):
        return self.run(
            ["exec", "--id", self.sandbox_id, "--run-as", "System" if system else "ExistingLogin", "--command", command, "--working-directory", working_directory, "--raw"], timeout=timeout
        )

    def launch(self, command: str, *, working_directory: str):
        return subprocess.Popen(
            ["wsb.exe", "exec", "--id", self.sandbox_id, "--run-as", "ExistingLogin", "--command", command, "--working-directory", working_directory, "--raw"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def wait(self, marker: Path, process: Any, timeout: float):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker.is_file():
                return
            if process.poll() is not None:
                raise RuntimeError("Guest runner exited without terminal result")
            time.sleep(0.25)
        raise TimeoutError("Guest session timeout; no retry authorized")

    def close(self):
        # Stop only the preallocated ID, including uncertain startup outcomes.
        try:
            if self.borrowed:
                self.cleanup = "retained_borrowed_sandbox"
                return
            if self.start_attempted:
                if not self.created:
                    try:
                        parsed = json.loads(self.run(["list", "--raw"], timeout=15).stdout)
                        environments = parsed["WindowsSandboxEnvironments"]
                        if isinstance(environments, list) and not any(item.get("Id") == self.sandbox_id for item in environments):
                            self.start_attempted = False
                            self.cleanup = "no_session_created"
                            return
                    except (RuntimeError, ValueError, KeyError, TypeError):
                        pass
                self.progress("wsb.stop")
                try:
                    self.run(["stop", "--id", self.sandbox_id, "--raw"], timeout=60)
                except SandboxFailure as error:
                    error.cleanup = self.cleanup
                    raise
                self.start_attempted = False
                self.cleanup = "stopped_owned_sandbox"
                self.progress("wsb.stopped")
        finally:
            if self.connection and self.connection.poll() is None:
                self.connection.terminate()  # Exact owned Popen, not process-name termination.
                try:
                    self.connection.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self.connection.kill()
                    self.connection.wait(timeout=10)

    def __exit__(self, *args):
        try:
            if self.created and self.keep_open:
                self.cleanup = "retained_owned_sandbox"
                self.progress("wsb.retained")
            else:
                self.close()
        finally:
            if len(args) > 1 and isinstance(args[1], SandboxFailure):
                args[1].cleanup = self.cleanup
