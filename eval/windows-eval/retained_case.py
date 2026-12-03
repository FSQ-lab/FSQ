# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Fixed host entry for one case in an explicitly selected, prepared Sandbox."""

from __future__ import annotations

import subprocess
import uuid

from calculator_artifact import share_calculator_artifact
from case_control import finish_controller, load_bound_request, publish_request, recover_automation
from goal_context import CHROME_OVERRIDES
from output_layout import write_json
from session_reset import APP_LIFECYCLE, DEBUG_MODE, require_execution_support
from waa_eval import sha256
from wsb_driver import EVAL_ROOT, SandboxSession


def build_request(args, case, sources, sandbox_id):
    examples = args.waa_repo.resolve() / "src" / "win-arena-container" / "client" / "evaluation_examples_windows"
    seed = args.waa_repo / "src" / "win-arena-container" / "client" / "desktop_env" / "assets" / "history_empty.sqlite"
    identity = case.identity()
    request = {
        "sandbox_id": sandbox_id,
        "domain": case.domain,
        "case_id": case.task_id,
        "case_relative": str(case.path.relative_to(examples)),
        "case_sha256": identity["sha256"],
        "fsq_sources": dict(sources),
        "guest_sites": [rf"C:\waa_site_{index}" for index in range(len(args.site_packages + args.optional_site_packages))],
        "fsq_timeout": args.fsq_timeout,
        "runtime_python_sha256": sha256(args.python_base / "python.exe"),
        "config_snapshot_sha256": sha256(args.fsq_config_snapshot / "config.yaml") if args.fsq_config_snapshot else None,
        "has_assets": bool(args.asset_cache),
        "allow_case_downloads": args.allow_case_downloads,
        "reference_seed_sha256": sha256(seed) if seed.is_file() else None,
        "application_catalogue_sha256": sha256(EVAL_ROOT.parents[1] / "fsq_agent" / "config" / "applications.windows.yaml"),
        "case_overrides_sha256": sha256(CHROME_OVERRIDES) if case.domain == "chrome" else None,
        "session_mode": DEBUG_MODE,
        "application_lifecycle": APP_LIFECYCLE,
        "reset_between_cases": False,
        "verify_session_reuse": False,
        "diagnose_applications": args.diagnose_applications,
    }
    return request


def execute_retained_case(args, case, sources, directory):
    """Borrowed VM ownership is never promoted into automatic shutdown authority."""
    require_execution_support(case.domain, retained=True)
    session = SandboxSession.attach(args.retained_sandbox_id)
    folder = directory / case.task_id
    folder.mkdir(parents=True, exist_ok=True)
    guest = r"C:\waa_eval_case_" + uuid.uuid4().hex[:8]
    request = build_request(args, case, sources, session.sandbox_id)
    if getattr(args, "calculator_artifact", None) and case.domain == "windows_calc":
        request["calculator_artifact_manifest_sha256"] = share_calculator_artifact(session, args.calculator_artifact)
    request = publish_request(folder, request, session.sandbox_id)
    lifecycle = {
        "stage": "allocated",
        "sandbox_id": session.sandbox_id,
        "request_id": request["request_id"],
        "sandbox_ownership": "borrowed",
        "cleanup": "retained_borrowed_sandbox",
        "guest_exchange": guest,
        "session_mode": DEBUG_MODE,
    }
    write_json(directory / "lifecycle.json", lifecycle)
    process = None
    try:
        session.share(folder, guest, writable=True)
        load_bound_request(folder / "request.json", session.sandbox_id)
        command = subprocess.list2cmdline(
            [r"C:\waa_python\python.exe", "-X", "utf8", r"C:\waa_eval\guest_runner.py", "--retained-case", "--request", guest + r"\request.json", "--sandbox-id", session.sandbox_id]
        )
        lifecycle["stage"] = "guest.execute"
        write_json(directory / "lifecycle.json", lifecycle)
        process = session.launch(command, working_directory=guest)
        result = finish_controller(session, folder / "result.json", process, args.session_timeout, request, case=True)
        if result.get("application_cleanup") == "failed":
            lifecycle["automation_stop"] = recover_automation(session, folder, request, guest, retained=True)
        result.update(cleanup="retained_borrowed_sandbox", session_mode=DEBUG_MODE)
        lifecycle["stage"] = "completed" if result.get("status") in {"scored", "diagnosed"} else "blocked"
        return [result]
    except (Exception, KeyboardInterrupt) as error:
        lifecycle.update(stage="blocked", error_type=type(error).__name__)
        if process is not None and process.poll() is None:
            lifecycle["automation_stop"] = recover_automation(session, folder, request, guest, retained=True)
            lifecycle["required_action"] = "Verify guest automation stopped before any further case; this entry never automatically stops a borrowed VM."
        raise
    finally:
        write_json(directory / "lifecycle.json", lifecycle)
        if process is not None and process.poll() is None:
            process.terminate()  # Host proxy only; the borrowed VM is never stopped here.
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
