# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Bound request identity and narrowly scoped evaluation automation cancellation."""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

from native_rules import require_guest
from output_layout import read_json, write_json
from session_reset import ResetFailure, process_record, stop_verified
from waa_eval import sha256


class RequestIdentityError(ValueError):
    pass


def publish_request(directory, request, sandbox_id):
    if not sandbox_id or request.get("sandbox_id") != sandbox_id or any(entry.get("sandbox_id") != sandbox_id for entry in request.get("cases", [])):
        raise RequestIdentityError("Request Sandbox identity differs from the current session")
    request = dict(request, request_id=uuid.uuid4().hex)
    write_json(directory / "request.json", request)
    write_json(
        directory / "request-binding.json",
        {"sandbox_id": sandbox_id, "request_id": request["request_id"], "request_sha256": sha256(directory / "request.json")},
    )
    return request


def load_bound_request(path, sandbox_id):
    request = read_json(path)
    binding = read_json(path.with_name("request-binding.json"))
    if (
        not sandbox_id
        or request.get("sandbox_id") != sandbox_id
        or binding.get("sandbox_id") != sandbox_id
        or not isinstance(request.get("request_id"), str)
        or len(request["request_id"]) != 32
        or binding.get("request_id") != request["request_id"]
        or binding.get("request_sha256") != sha256(path)
        or any(entry.get("sandbox_id") != sandbox_id for entry in request.get("cases", []))
    ):
        raise RequestIdentityError("Request binding does not match the current Sandbox")
    try:
        uuid.UUID(hex=request["request_id"])
    except ValueError:
        raise RequestIdentityError("Invalid request binding nonce") from None
    return request


def validate_terminal(result, request, *, case=False):
    if result.get("sandbox_id") != request["sandbox_id"] or result.get("request_id") != request["request_id"]:
        raise RequestIdentityError("Guest terminal identity does not match the bound request")
    if case and (result.get("id", result.get("case_id")) != request["case_id"] or result.get("case_sha256") != request["case_sha256"]):
        raise RequestIdentityError("Guest case identity does not match the bound request")


def finish_controller(session, marker, process, timeout, request, *, case=False):
    session.wait(marker, process, timeout)
    # Validate only after the guest's final write, not an earlier result snapshot.
    if hasattr(process, "wait"):
        try:
            code = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            result = read_json(marker)
            validate_terminal(result, request, case=case)
            if result.get("application_cleanup") != "closed_verified_app_and_helpers":
                raise
            process.terminate()  # The exact owned host proxy, never the Sandbox.
            process.wait(timeout=10)
        else:
            if code != 0:
                raise RuntimeError("Guest controller exited unsuccessfully")
    result = read_json(marker)
    validate_terminal(result, request, case=case)
    return result


def _helper_images(spec):
    images = {
        r"c:\waa_python\python.exe",
        str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe").casefold(),
        str(Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe").casefold(),
    }
    images.update(str(Path(site) / "playwright" / "driver" / "node.exe").casefold() for site in spec["guest_sites"])
    return images


def register_automation(spec, exchange, cli):
    if not spec.get("request_id"):
        return  # Direct internal tests/probes do not publish cancellation authority.
    require_guest()
    import psutil

    try:
        process = psutil.Process(cli.pid)
        cli_identity = process_record(process)
    except psutil.NoSuchProcess:
        write_json(exchange / "automation-owner.json", {"sandbox_id": spec["sandbox_id"], "request_id": spec["request_id"], "status": "cli_already_exited"})
        return
    if process.exe().casefold() != r"c:\waa_python\python.exe" or process.username().rsplit("\\", 1)[-1].casefold() != "wdagutilityaccount" or process.ppid() != os.getpid():
        raise ResetFailure("automation_launcher_identity_unverified")
    write_json(
        exchange / "automation-owner.json",
        {"sandbox_id": spec["sandbox_id"], "request_id": spec["request_id"], "controller": process_record(psutil.Process()), "cli": cli_identity},
    )


def cancellation_requested(spec, exchange):
    if not spec.get("request_id"):
        return False
    marker = exchange / ("cancel-" + spec["request_id"] + ".json")
    if not marker.is_file():
        return False
    value = read_json(marker)
    if value != {"sandbox_id": spec["sandbox_id"], "request_id": spec["request_id"]}:
        raise RequestIdentityError("Cancellation request identity mismatch")
    return True


def stop_automation(spec, exchange, *, attempt_id=None):
    require_guest()
    import psutil

    attempt_id = attempt_id or uuid.uuid4().hex
    if len(attempt_id) != 32:
        raise RequestIdentityError("Invalid automation stop attempt")
    uuid.UUID(hex=attempt_id)
    result = {
        "sandbox_id": spec["sandbox_id"],
        "request_id": spec["request_id"],
        "stop_attempt_id": attempt_id,
        "status": "unverified",
        "identity_verified": False,
        "automation_running": None,
        "stopped": [],
    }
    path = exchange / ("automation-stop-" + spec["request_id"] + "-" + attempt_id + ".json")
    owned = []
    attempted = False
    failed_record = None

    def matches(process, record):
        return process_record(process) == record and process.username().rsplit("\\", 1)[-1].casefold() == "wdagutilityaccount"

    try:
        write_json(exchange / ("cancel-" + spec["request_id"] + ".json"), {"sandbox_id": spec["sandbox_id"], "request_id": spec["request_id"]})
        owner_path = exchange / "automation-owner.json"
        if not owner_path.is_file():
            result["status"] = "no_registered_automation"
            return result
        owner = read_json(owner_path)
        if owner.get("sandbox_id") != spec["sandbox_id"] or owner.get("request_id") != spec["request_id"]:
            raise RequestIdentityError("Automation owner binding mismatch")
        if owner.get("status") == "cli_already_exited":
            result["status"] = "cli_not_running"
            return result
        cli = psutil.Process(owner["cli"]["pid"])
        if not matches(cli, owner["cli"]) or cli.exe().casefold() != r"c:\waa_python\python.exe" or cli.ppid() != owner["controller"]["pid"] or cli.pid == os.getpid():
            raise RequestIdentityError("Automation PID identity mismatch")
        owned.append(owner["cli"])
        for child in cli.children(recursive=True):
            image = child.exe().casefold()
            if image not in _helper_images(spec):
                if Path(image).name in {"python.exe", "pythonw.exe", "node.exe", "cmd.exe", "powershell.exe"}:
                    raise RequestIdentityError("Unverified automation child image")
                continue  # GUI applications and unrelated executables are not cancellation targets.
            if child.username().rsplit("\\", 1)[-1].casefold() != "wdagutilityaccount" or child.create_time() < owner["cli"]["created"]:
                raise RequestIdentityError("Automation child identity mismatch")
            owned.append(process_record(child))
        result["identity_verified"] = True
        for record in owned:  # Parent first: no new model helpers can be spawned.
            attempted = True
            failed_record = record
            try:
                stop_verified(record, psutil.Process)
                result["stopped"].append(record)
            except psutil.NoSuchProcess:
                continue
            finally:
                # The except path below may authorize shutdown only for the
                # exact still-running process whose stop actually failed.
                if record in result["stopped"]:
                    failed_record = None
        result.update(status="stopped", automation_running=False)
        return result
    except psutil.NoSuchProcess:
        result["status"] = "cli_not_running"
        return result
    except RequestIdentityError:
        result["status"] = "identity_unverified"
        return result
    except ResetFailure:
        result["status"] = "identity_unverified"
        return result
    except Exception as error:
        result["error_type"] = type(error).__name__
        # A failed inspection is not evidence that an owned automation process is active.
        if attempted and result["identity_verified"] and failed_record is not None:
            try:
                if matches(psutil.Process(failed_record["pid"]), failed_record):
                    result.update(status="stop_failed", automation_running=True)
            except psutil.NoSuchProcess:
                pass
            except (OSError, psutil.Error):
                result["automation_running"] = None
        return result
    finally:
        write_json(path, result)


def recover_automation(session, directory, request, guest_exchange, *, retained=False):
    """Request a bound helper stop. Missing/untrusted evidence never authorizes VM stop."""
    result = {"status": "unverified", "identity_verified": False, "automation_running": None}
    try:
        load_bound_request(directory / "request.json", session.sandbox_id)
        attempt = uuid.uuid4().hex
        command = [
            r"C:\waa_python\python.exe",
            "-X",
            "utf8",
            r"C:\waa_eval\guest_runner.py",
            "--request",
            guest_exchange + r"\request.json",
            "--sandbox-id",
            session.sandbox_id,
            "--stop-automation",
            "--stop-attempt-id",
            attempt,
        ]
        if retained:
            command.append("--retained-case")
        session.exec(subprocess.list2cmdline(command), working_directory=guest_exchange, timeout=60)
        result = read_json(directory / ("automation-stop-" + request["request_id"] + "-" + attempt + ".json"))
        validate_terminal(result, request)
        if result.get("stop_attempt_id") != attempt:
            raise RequestIdentityError("Automation stop acknowledgement is stale")
    except (Exception, KeyboardInterrupt) as error:
        result = {"status": "unverified", "identity_verified": False, "automation_running": None, "error_type": type(error).__name__}
    return result


def may_emergency_close(session, stop_result):
    return (
        getattr(session, "created", False)
        and not getattr(session, "borrowed", False)
        and stop_result.get("status") == "stop_failed"
        and stop_result.get("identity_verified") is True
        and stop_result.get("automation_running") is True
    )
