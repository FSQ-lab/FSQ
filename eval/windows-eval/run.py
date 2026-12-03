# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Inventory or explicitly execute original WAA cases in isolated disposable guests."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from application_reports import emit_application_result
from calculator_artifact import download_calculator_artifact, load_calculator_artifact, share_calculator_artifact
from case_control import finish_controller, load_bound_request, may_emergency_close, publish_request, recover_automation, validate_terminal
from chrome_artifact import load_chrome_artifact, provision_chrome
from diagnostics import SandboxFailure, error_evidence
from goal_context import CHROME_OVERRIDES, build_goal_context
from native_rules import case_coverage
from notepad_artifact import load_artifact, provision_notepad
from output_layout import auxiliary_directory, create_run_directory, read_json, save_report, update_index, write_json
from retained_case import execute_retained_case
from session_reset import APP_LIFECYCLE, DEBUG_MODE, ResetFailure, execution_mode, require_execution_support, reset_contract
from waa_eval import CaseSuite, sha256
from wsb_driver import EVAL_ROOT, SandboxSession, contained_output

DEFAULT_WAA = Path(r"C:\Users\toyu\code\WindowsAgentArena")
FSQ_ROOT = EVAL_ROOT.parents[1]

# System commands are fixed guest compatibility creation and verified app deployment.
# No host runtime, provider file, arbitrary case or user bootstrap runs as System.
COMPATIBILITY = r"""
$ErrorActionPreference = 'Stop'
if (!(Test-Path 'C:\Users\WDAGUtilityAccount')) { throw 'Guest profile missing' }
foreach ($folder in @('Documents','Downloads','Desktop','Pictures','Music','Videos')) {
  New-Item -ItemType Directory -Force -Path "C:\Users\WDAGUtilityAccount\$folder" | Out-Null
}
if (Test-Path 'C:\Users\Docker') { throw 'Unexpected existing Docker profile' }
cmd.exe /c 'mklink /J C:\Users\Docker C:\Users\WDAGUtilityAccount'
if ($LASTEXITCODE -ne 0) { throw 'Guest junction failed' }
New-Item -ItemType Directory -Force -Path 'C:\home' | Out-Null
if (Test-Path 'C:\home\user') { throw 'Unexpected existing mixed-path profile' }
cmd.exe /c 'mklink /J C:\home\user C:\Users\WDAGUtilityAccount'
if ($LASTEXITCODE -ne 0) { throw 'Original mixed-path guest junction failed' }
"""


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--waa-repo", type=Path, default=DEFAULT_WAA)
    parser.add_argument("--variant", choices=["examples", "examples_noctxt"], default="examples")
    parser.add_argument("--smoke", action="store_true", help="Only the original two Notepad cases")
    parser.add_argument("--domain", action="append")
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--output", type=Path, default=EVAL_ROOT / "output")
    parser.add_argument("--execute", action="store_true", help="Opt in to real Sandbox execution")
    parser.add_argument("--diagnose-applications", action="store_true", help="Inspect guest application files and public FSQ inventory only; no setup, inference or scoring")
    parser.add_argument("--verify-session-reuse", action="store_true", help="Exactly two same-app cases; provider-free reset probes, no case setup, inference or scoring")
    parser.add_argument("--confirm-isolated-desktop", action="store_true")
    parser.add_argument("--runtime-python", type=Path, help="Explicit ready FSQ runtime identity")
    parser.add_argument("--python-base", type=Path, help="Its sys.base_prefix with python.exe")
    parser.add_argument("--site-packages", action="append", type=Path, help="Existing FSQ runtime dependency folders ONLY; no WAA dependencies")
    parser.add_argument("--optional-site-packages", action="append", type=Path, default=[], help="Already-installed generic library targets, read-only; NEVER install/download")
    parser.add_argument("--fsq-config-snapshot", type=Path, help="Private config.yaml + auth under eval/.runtime (legacy output also accepted)")
    parser.add_argument("--asset-cache", type=Path, help="Offline original assets named by SHA256(URL), under eval/.cache (legacy output also accepted)")
    parser.add_argument("--allow-case-downloads", action="store_true", help="Guest-only original benchmark asset downloads; default offline")
    parser.add_argument("--dll-dir", type=Path, help="Parent-prepared VC/MFC DLL directory")
    parser.add_argument("--guest-bootstrap", type=Path, help="Optional eval-local guest-only application preparation PowerShell script")
    parser.add_argument("--notepad-artifact", type=Path, help="Pinned official Win32 Notepad directory; deploy only if missing, before guest desktop connection")
    parser.add_argument("--chrome-artifact", type=Path, help="Verified pinned Chrome MSI directory; install only in the owned Sandbox")
    calculator = parser.add_mutually_exclusive_group()
    calculator.add_argument("--calculator-artifact", type=Path, help="Verified official Calculator Appx/MSIX cache directory; installation is guest-user-only")
    calculator.add_argument("--download-calculator", action="store_true", help="Explicitly download official Microsoft Store Calculator packages; never install on host or bypass agreements/licensing")
    parser.add_argument("--accept-calculator-package-agreements", action="store_true", help="Explicit consent to Calculator package agreements; requires --download-calculator")
    parser.add_argument("--baseline-label", help="Required explicit baseline description, not an equivalence assertion")
    parser.add_argument("--fsq-timeout", type=int, default=1200)
    parser.add_argument("--session-timeout", type=int, default=1800)
    policy = parser.add_mutually_exclusive_group()
    policy.add_argument("--reset-between-cases", action="store_true", help="Restore the finite app baseline before each case; opt-in scoring mode")
    policy.add_argument("--restart-sandbox-per-case", action="store_true", help="Use a fresh Sandbox for each case; the final Sandbox is retained unless --close-sandbox")
    parser.add_argument("--close-sandbox", action="store_true", help="Close a newly owned Sandbox after verified terminal completion; identity errors remain preserved")
    parser.add_argument(
        "--retained-sandbox-id", type=lambda value: str(uuid.UUID(value)), help="Run exactly one case in this explicitly selected, already-prepared Sandbox; never creates or stops that VM"
    )
    args = parser.parse_args()
    if args.download_calculator and (not args.execute or args.diagnose_applications):
        parser.error("--download-calculator requires --execute without --diagnose-applications")
    if args.accept_calculator_package_agreements and not args.download_calculator:
        parser.error("--accept-calculator-package-agreements requires --download-calculator")
    if args.retained_sandbox_id and (
        not args.execute
        or args.reset_between_cases
        or args.verify_session_reuse
        or args.restart_sandbox_per_case
        or args.close_sandbox
        or args.guest_bootstrap
        or args.notepad_artifact
        or args.chrome_artifact
    ):
        parser.error("--retained-sandbox-id requires execution without reset/restart/close or guest bootstrap options")
    return args


def selected_session_mode(args):
    return execution_mode(
        reset=getattr(args, "reset_between_cases", False) or getattr(args, "verify_session_reuse", False),
        restart=getattr(args, "restart_sandbox_per_case", False),
    )


def preserve_case_evidence(source, destination, result):
    """Publish only declared evidence, never guest-private runtime or credentials."""
    if source.resolve() == destination.resolve():
        return
    files = result.get("fsq_evidence", {}).get("files", []) + [item for item in result.get("evidence_files", []) if item.get("status") == "preserved"]
    for item in files:
        original = source / item["path"]
        target = destination / item["path"]
        if original.is_symlink() or not original.resolve().is_relative_to(source.resolve()) or not original.is_file():
            raise ValueError("Unsafe or missing per-case session evidence")
        if not target.resolve().is_relative_to(destination.resolve()) or sha256(original) != item["sha256"]:
            raise ValueError("Per-case session evidence path/hash mismatch")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)


def execute_case(args, case, sources, directory: Path):
    """Compatibility callable for a single-case diagnostic; normal runs group by app."""
    coverage = case_coverage(case.load())
    if not coverage["fully_supported"] and not args.diagnose_applications:
        return {"status": "blocked_rule", "score": None, "errors": coverage["gaps"], "coverage": coverage, "cleanup": "no_sandbox_started"}
    return execute_application(args, [case], sources, directory.parent)[0]


def execute_application(args, cases, sources, directory: Path, *, close_on_exit=None):
    domain = cases[0].domain
    session_mode = selected_session_mode(args)
    if close_on_exit is None:
        close_on_exit = getattr(args, "close_sandbox", False)
    if any(case.domain != domain for case in cases):
        raise ValueError("An app session cannot cross original app domains")
    if not args.diagnose_applications:
        capability = "reset" if getattr(args, "reset_between_cases", False) or getattr(args, "verify_session_reuse", False) else "execution"
        try:
            if capability == "reset":
                reset_contract(domain)
            require_execution_support(domain)
        except ResetFailure as error:
            directory.mkdir(parents=True, exist_ok=True)
            write_json(
                directory / "lifecycle.json",
                {
                    "stage": "blocked_" + capability,
                    "reason": str(error),
                    "domain": domain,
                    "session_mode": session_mode,
                    "application_lifecycle": APP_LIFECYCLE,
                    "cleanup": "no_sandbox_started",
                },
            )
            return [
                {
                    "status": "blocked_" + capability,
                    "score": None,
                    "case_sha256": case.identity()["sha256"],
                    "errors": [{"reason": str(error), "domain": domain}],
                    capability: {"status": "unsupported"},
                    "session_mode": session_mode,
                    "cleanup": "no_sandbox_started",
                }
                for case in cases
            ]
    directory.mkdir(parents=True, exist_ok=True)
    packages = args.site_packages + args.optional_site_packages
    bootstrap_source = args.guest_bootstrap
    if not bootstrap_source and not args.diagnose_applications:
        bootstrap_source = {"chrome": EVAL_ROOT / "bootstrap-chrome-user.ps1", "msedge": EVAL_ROOT / "bootstrap-edge.ps1"}.get(domain)
    guest_sites = [rf"C:\waa_site_{i}" for i in range(len(packages))]
    examples = args.waa_repo.resolve() / "src/win-arena-container/client/evaluation_examples_windows"
    reference_seed = args.waa_repo / "src/win-arena-container/client/desktop_env/assets/history_empty.sqlite"
    request = {
        "domain": domain,
        "fsq_sources": sources,
        "guest_sites": guest_sites,
        "fsq_timeout": args.fsq_timeout,
        "has_assets": bool(args.asset_cache),
        "allow_case_downloads": args.allow_case_downloads,
        "reference_seed_sha256": sha256(reference_seed) if reference_seed.is_file() else None,
        "bootstrap": r"C:\waa_bootstrap\bootstrap.ps1" if bootstrap_source else None,
        "diagnose_applications": args.diagnose_applications,
        "verify_session_reuse": getattr(args, "verify_session_reuse", False),
        "session_mode": session_mode,
        "reset_between_cases": getattr(args, "reset_between_cases", False) or getattr(args, "verify_session_reuse", False),
        "case_overrides_sha256": sha256(CHROME_OVERRIDES) if domain == "chrome" else None,
        "calculator_artifact_manifest_sha256": sha256(args.calculator_artifact / "manifest.json") if domain == "windows_calc" and getattr(args, "calculator_artifact", None) else None,
        "cases": [],
    }
    (directory / "compatibility.ps1").write_text(COMPATIBILITY, encoding="utf-8")
    process = None
    lifecycle = {"stage": "allocated", "history": [], "cleanup": "no_session_created"}

    def progress(stage):
        lifecycle["stage"] = stage
        lifecycle["history"].append(stage)
        if stage not in {"wsb.stop", "wsb.stopped", "wsb.retained"}:
            lifecycle["operation_stage"] = stage
        if stage == "wsb.created":
            lifecycle["cleanup"] = "uncertain"
        if stage == "wsb.stopped":
            lifecycle["cleanup"] = "stopped_owned_sandbox"
        if stage == "wsb.retained":
            lifecycle["cleanup"] = "retained_owned_sandbox"
        write_json(directory / "lifecycle.json", lifecycle)

    session = SandboxSession(progress=progress, keep_open=not close_on_exit)
    lifecycle.update(
        {
            "sandbox_id": session.sandbox_id,
            "domain": domain,
            "session_mode": session_mode,
            "close_on_exit": close_on_exit,
            "stop_command": ["wsb.exe", "stop", "--id", session.sandbox_id, "--raw"],
        }
    )
    applications = []
    progress("allocated")
    request["sandbox_id"] = session.sandbox_id
    for case in cases:
        case_dir = directory / case.task_id
        case_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "case_id": case.task_id,
            "case_relative": str(case.path.relative_to(examples)),
            "case_sha256": case.identity()["sha256"],
            "sandbox_id": session.sandbox_id,
        }
        request["cases"].append(entry)
        write_json(case_dir / "request.json", entry)
    request = publish_request(directory, request, session.sandbox_id)
    lifecycle["request_id"] = request["request_id"]
    progress("request.bound")
    load_bound_request(directory / "request.json", session.sandbox_id)
    with session:
        # A single app exchange is mounted once. Each case has a distinct child directory.
        session.share(directory, r"C:\waa_exchange", writable=True)
        session.share(examples, r"C:\waa_cases")  # JSON only; no upstream executable Python mount.
        if request["reference_seed_sha256"]:
            session.share(args.waa_repo / "src/win-arena-container/client/desktop_env/assets", r"C:\waa_reference_assets")
        session.share(FSQ_ROOT, r"C:\fsq_source")
        session.share(EVAL_ROOT, r"C:\waa_eval")
        if domain == "windows_calc" and getattr(args, "calculator_artifact", None):
            if share_calculator_artifact(session, args.calculator_artifact) != request["calculator_artifact_manifest_sha256"]:
                raise ValueError("Calculator artifact changed before sharing")
        session.share(args.python_base, r"C:\waa_python")
        if args.fsq_config_snapshot:
            session.share(args.fsq_config_snapshot, r"C:\fsq_config")
        for host, guest in zip(packages, guest_sites, strict=True):
            session.share(host, guest)
        if args.dll_dir:
            session.share(args.dll_dir, r"C:\waa_dlls")
        if args.asset_cache:
            session.share(args.asset_cache, r"C:\waa_assets")
        if bootstrap_source:
            # Only a single parent-authored eval-local script, not an arbitrary host directory.
            bootstrap = directory / "bootstrap"
            bootstrap.mkdir()
            (bootstrap / "bootstrap.ps1").write_bytes(bootstrap_source.read_bytes())
            session.share(bootstrap, r"C:\waa_bootstrap")
        if args.notepad_artifact and domain == "notepad":
            progress("notepad.provision")
            applications.append(provision_notepad(session, args.notepad_artifact, directory))
        if args.chrome_artifact and domain == "chrome":
            progress("chrome.provision")
            applications.append(provision_chrome(session, args.chrome_artifact, directory))
        session.connect()
        if not args.diagnose_applications:
            session.exec("powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\waa_exchange\\compatibility.ps1", working_directory=r"C:\waa_exchange", system=True)
        command = subprocess.list2cmdline([r"C:\waa_python\python.exe", "-X", "utf8", r"C:\waa_eval\guest_runner.py", "--request", r"C:\waa_exchange\request.json", "--sandbox-id", session.sandbox_id])
        try:
            load_bound_request(directory / "request.json", session.sandbox_id)
            progress("guest.execute")
            process = session.launch(command, working_directory=r"C:\waa_exchange")
            terminal = finish_controller(session, directory / "session-result.json", process, args.session_timeout * len(cases) + 600, request)
            for case in cases:
                path = directory / case.task_id / "result.json"
                if path.is_file():
                    validate_terminal(read_json(path), dict(request, **next(entry for entry in request["cases"] if entry["case_id"] == case.task_id)), case=True)
            if terminal.get("reason") == "process_cleanup_failed":
                stop_result = recover_automation(session, directory, request, r"C:\waa_exchange")
                lifecycle["automation_stop"] = stop_result
                close_on_exit = may_emergency_close(session, stop_result)
                session.keep_open = not close_on_exit
                if close_on_exit:
                    lifecycle["forced_close_reason"] = "verified_owned_automation_stop_failed"
                write_json(directory / "lifecycle.json", lifecycle)
        except BaseException as error:
            stop_result = {"status": "no_running_controller", "identity_verified": False, "automation_running": None}
            if process is not None and process.poll() is None:
                stop_result = recover_automation(session, directory, request, r"C:\waa_exchange")
            lifecycle.update(error_type=type(error).__name__, automation_stop=stop_result)
            close_on_exit = may_emergency_close(session, stop_result)
            session.keep_open = not close_on_exit
            if close_on_exit:
                lifecycle["forced_close_reason"] = "verified_owned_automation_stop_failed"
            else:
                lifecycle["preserved_reason"] = "failure_does_not_authorize_sandbox_shutdown"
                lifecycle["required_action"] = "Inspect the preserved guest and resolve any unconfirmed automation before another case; metadata errors are not shutdown authority."
            write_json(directory / "lifecycle.json", lifecycle)
            raise
        finally:
            # End only the owned host CLI proxy; guest state is retained by default.
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
    results = []
    for case in cases:
        path = directory / case.task_id / "result.json"
        if path.is_file():
            result = json.loads(path.read_bytes())
            if result.get("case_sha256") != case.identity()["sha256"] or result.get("sandbox_id") != session.sandbox_id:
                raise RuntimeError("Guest case identity mismatch")
        else:
            result = {
                "status": "pending_session_stopped",
                "score": None,
                "attempted": False,
                "case_sha256": case.identity()["sha256"],
                "sandbox_id": session.sandbox_id,
                "reason": terminal.get("reason", "app_session_stopped"),
                "reset": {"status": "not_attempted", "baseline_id": terminal.get("baseline_id")},
            }
        result.update({"cleanup": "stopped_owned_sandbox" if close_on_exit else "retained_owned_sandbox", "session_mode": session_mode})
        result["app_session"] = terminal
        if terminal.get("reason") == "process_cleanup_failed":
            result.update({"status": "blocked_reset" if request["reset_between_cases"] else "blocked_guest", "score": None, "cleanup_error": "guest_process_cleanup_failed"})
        if applications:
            result["applications"] = result.get("applications", []) + applications
        write_json(path, result)
        results.append(result)
    if not close_on_exit:
        print(f"Sandbox retained for debugging: {session.sandbox_id}\nStop explicitly: wsb stop --id {session.sandbox_id} --raw", file=sys.stderr)
    return results


def main():
    args = arguments()
    session_mode = selected_session_mode(args)
    suite = CaseSuite(args.waa_repo, args.variant)
    selected = suite.select(smoke=args.smoke, domains=args.domain, ids=args.case_id)
    goal_policies = {case.domain: build_goal_context(case.load(), case_sha256=case.identity()["sha256"])["policy"] for case in selected}
    unique_goal_policies = set(goal_policies.values())
    if getattr(args, "verify_session_reuse", False) and (not args.execute or args.diagnose_applications or len(selected) != 2 or len({c.domain for c in selected}) != 1):
        raise ValueError("Reuse verification requires --execute and exactly two cases from one app")
    if args.diagnose_applications and (not args.execute or len(selected) != 1 or args.guest_bootstrap or args.notepad_artifact or args.chrome_artifact):
        raise ValueError("Application diagnostics requires --execute, exactly one selected case and no bootstrap")
    output = contained_output(EVAL_ROOT, args.output)
    output.mkdir(parents=True, exist_ok=True)
    mode = (
        "verification"
        if getattr(args, "verify_session_reuse", False)
        else "diagnostics"
        if args.diagnose_applications
        else ("debug" if session_mode == DEBUG_MODE else "execution")
        if args.execute
        else "inventory"
    )
    scope = selected[0].domain if len({case.domain for case in selected}) == 1 else "all-windows"
    if len(selected) == 1:
        scope += "-" + selected[0].task_id[:8]
    directory = create_run_directory(output, mode, scope)
    inventory = suite.inventory()
    sources = {str(p.relative_to(FSQ_ROOT)): sha256(p) for p in sorted((FSQ_ROOT / "fsq_agent").rglob("*.py"))}
    revision = subprocess.run(["git", "-C", str(FSQ_ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    report = {
        "task_id": "WAA-SANDBOX-001",
        "scoring_implementation": "native-repair/v2",
        "execution_goal_policy": next(iter(unique_goal_policies)) if len(unique_goal_policies) == 1 else "mixed_execution_goals/v1",
        "application_lifecycle": APP_LIFECYCLE,
        "execution_goal_policies": goal_policies,
        "eval_data_sources": {CHROME_OVERRIDES.name: sha256(CHROME_OVERRIDES)},
        "mode": mode,
        "session_mode": session_mode,
        "close_sandbox": getattr(args, "close_sandbox", False),
        "state": "running" if args.execute else "inventory",
        "fsq_revision": revision,
        "fsq_sources": sources,
        "eval_sources": {p.name: sha256(p) for p in sorted(EVAL_ROOT.glob("*.py"))},
        "original_suite": inventory,
        "selected": [c.identity() for c in selected],
        "baseline_label": args.baseline_label,
        "results": [],
        "non_equivalences": [
            "Windows Sandbox image is not the original WAA Docker/QEMU application snapshot.",
            "Docker profile paths alias WDAGUtilityAccount inside the guest; account identity differs.",
            "Original /home/user paths alias the guest profile at C:\\home\\user; not a Linux VM.",
            "Native guest screenshots replace QEMU observations; FSQ owns observation/action loop.",
            "FSQ CLI does not emit WAA FAIL/DONE action tokens; infeasible cases are unscored.",
            "Scoring is an eval-owned finite native rewrite, not imported upstream code.",
            "Unsupported setup/getter/metric rules are inventoried and unscored, never approximated.",
            "Environment/metric errors are unscored, unlike upstream exception-to-zero fallbacks.",
            "Raw CLI logs remain guest-only to prevent credential disclosure.",
            "Debug mode preserves app state and is not an isolated benchmark. Opt-in finite baseline reset is not whole-VM rollback; only per-case Sandbox restart provides a fresh guest.",
        ],
    }
    save_report(directory, report)
    update_index(output)
    if not args.execute:
        print(
            json.dumps(
                {"mode": "inventory", "full_cases": len(suite.cases), "selected_cases": len(selected), "coverage": inventory["coverage_summary"], "evidence": str(directory)}, ensure_ascii=False
            )
        )
        return 0
    case_dir = None
    try:
        validate_execution(args, inventory, report)
        domains = list(dict.fromkeys(case.domain for case in selected))
        for domain in domains:
            app_cases = [case for case in selected if case.domain == domain]
            case_dir = directory / domain
            groups = [[case] for case in app_cases] if getattr(args, "restart_sandbox_per_case", False) else [app_cases]
            for index, group in enumerate(groups):
                case_dir = directory / domain
                if getattr(args, "restart_sandbox_per_case", False):
                    case_dir = case_dir / "sessions" / group[0].task_id
                    results = execute_application(args, group, sources, case_dir, close_on_exit=index < len(groups) - 1 or getattr(args, "close_sandbox", False))
                else:
                    if getattr(args, "retained_sandbox_id", None):
                        results = execute_retained_case(args, group[0], sources, case_dir)
                    else:
                        results = execute_application(args, group, sources, case_dir)
                for case, result in zip(group, results, strict=True):
                    result.update({"domain": case.domain, "id": case.task_id})
                    destination = directory / domain / case.task_id
                    destination.mkdir(parents=True, exist_ok=True)
                    preserve_case_evidence(case_dir / case.task_id, destination, result)
                    write_json(destination / "result.json", result)
                    report["results"].append(result)
                save_report(directory, report)
            updated = update_index(output)
            if mode == "execution":
                emit_application_result(output, updated["applications"], domain, len(app_cases))
    except (Exception, KeyboardInterrupt) as exc:
        evidence = error_evidence(exc, "runtime.preparation" if case_dir is None else "execution")
        expected_session = None
        expected_request = None
        if case_dir is not None and (case_dir / "lifecycle.json").is_file():
            lifecycle = json.loads((case_dir / "lifecycle.json").read_bytes())
            if not isinstance(exc, SandboxFailure):
                evidence["stage"] = lifecycle.get("operation_stage", lifecycle["stage"])
                evidence["cleanup"] = lifecycle["cleanup"]
            evidence["lifecycle"] = str((case_dir / "lifecycle.json").relative_to(directory))
            expected_session = lifecycle.get("sandbox_id")
            expected_request = lifecycle.get("request_id")
        report["stopped"] = {"exception": type(exc).__name__, "status": "cancelled" if isinstance(exc, KeyboardInterrupt) else "blocked", **evidence}
        recorded = {(r["domain"], r["id"]) for r in report["results"]}
        for case in selected:
            if (case.domain, case.task_id) in recorded:
                continue
            details = directory / case.domain / case.task_id / "result.json"
            if getattr(args, "restart_sandbox_per_case", False):
                details = directory / case.domain / "sessions" / case.task_id / case.task_id / "result.json"
            request_path = details.with_name("request.json")
            try:
                request = json.loads(request_path.read_bytes()) if request_path.is_file() else {}
                if not isinstance(request, dict):
                    raise ValueError("Invalid request")
            except (OSError, ValueError):
                request = {}
            if details.is_file():
                try:
                    result = json.loads(details.read_bytes())
                    if (
                        not isinstance(result, dict)
                        or result.get("case_sha256") != case.identity()["sha256"]
                        or not expected_session
                        or result.get("sandbox_id") != expected_session
                        or not expected_request
                        or result.get("request_id") != expected_request
                    ):
                        raise ValueError("Invalid partial guest result identity")
                except (OSError, ValueError) as error:
                    if not isinstance(error, OSError):
                        shutil.copyfile(details, details.with_name("untrusted-result.json"))
                    result = {
                        "status": "blocked_guest",
                        "score": None,
                        "case_sha256": case.identity()["sha256"],
                        "sandbox_id": request.get("sandbox_id"),
                        "session_mode": session_mode,
                        "errors": [{"reason": "incomplete_or_mismatched_guest_result", "source_result_sha256": None if isinstance(error, OSError) else sha256(details)}],
                    }
                result["cleanup"] = evidence.get("cleanup", "uncertain")
            else:
                result = {
                    "status": "pending_session_stopped",
                    "score": None,
                    "attempted": False,
                    "reason": evidence["code"],
                    "case_sha256": case.identity()["sha256"],
                    "sandbox_id": request.get("sandbox_id"),
                    "reset": {"status": "not_attempted"},
                    "session_mode": session_mode,
                    "cleanup": evidence.get("cleanup", "uncertain") if request else "no_sandbox_started",
                }
            result.update({"domain": case.domain, "id": case.task_id})
            destination = directory / case.domain / case.task_id
            destination.mkdir(parents=True, exist_ok=True)
            preserve_case_evidence(details.parent, destination, result)
            report["results"].append(result)
        report["state"] = report["stopped"]["status"]
        save_report(directory, report)
        update_index(output)
        print(json.dumps({"status": report["stopped"]["status"], "error": evidence, "evidence": str(directory)}))
        return 130 if isinstance(exc, KeyboardInterrupt) else 2
    if args.diagnose_applications or getattr(args, "verify_session_reuse", False):
        expected_status = "verified_reset" if getattr(args, "verify_session_reuse", False) else "diagnosed"
        passed = all(result["status"] == expected_status for result in report["results"])
        report["state"] = "completed" if passed else "blocked"
        save_report(directory, report)
        update_index(output)
        print(json.dumps({"mode": mode, "results": report["results"], "evidence": str(directory)}))
        return 0 if passed else 2
    scored = [r for r in report["results"] if r["status"] == "scored"]
    report["summary"] = {
        "full_manifest_cases": len(suite.cases),
        "selected_cases": len(selected),
        "scored_cases": len(scored),
        "unscored_cases": len(selected) - len(scored),
        "rewritten_score_sum": sum(float(r["score"]) for r in scored),
        # No subset-only or FSQ-success aggregate disguised as full-suite accuracy.
        "full_suite_mean": (sum(float(r["score"]) for r in scored) / len(suite.cases) if mode == "execution" and len(scored) == len(suite.cases) else None),
    }
    report["state"] = "paused" if mode == "debug" and any(result.get("app_session", {}).get("status") == "stopped" for result in report["results"]) else "completed"
    save_report(directory, report)
    update_index(output)
    print(json.dumps({"summary": report["summary"], "evidence": str(directory)}))
    return 0 if len(scored) == len(selected) else 2


def validate_execution(args, inventory, report):
    verify = getattr(args, "verify_session_reuse", False)
    if getattr(args, "retained_sandbox_id", None) and len(report["selected"]) != 1:
        raise ValueError("Retained execution requires exactly one original case")
    if len({case["domain"] for case in report["selected"]}) > 1 and not getattr(args, "close_sandbox", False):
        raise ValueError("Retained Sandbox mode requires one app domain; select --domain/--smoke, or use --close-sandbox to release the slot between apps")
    if not args.confirm_isolated_desktop or not args.runtime_python or not args.python_base or not args.site_packages or (not args.fsq_config_snapshot and not verify) or not args.baseline_label:
        raise ValueError("Execution needs explicit isolation, runtime, packages, provider snapshot and baseline")
    if args.fsq_timeout <= 0 or args.session_timeout <= args.fsq_timeout:
        raise ValueError("Require 0 < FSQ timeout < whole session timeout")
    if not inventory["waa_worktree_clean"]:
        raise ValueError("Original WAA repository is dirty; exact reference execution blocked")
    if not args.runtime_python.is_file() or not (args.python_base / "python.exe").is_file():
        raise SandboxFailure("runtime.preparation", "python_path_missing", "Supply the confirmed existing FSQ runtime and its sys.base_prefix containing python.exe.")
    for package in args.site_packages + args.optional_site_packages:
        if not package.is_dir():
            raise SandboxFailure("runtime.preparation", "site_packages_missing", "Correct the existing read-only package directory; do not install packages.", path=str(package))
    if args.fsq_config_snapshot:
        snapshot = auxiliary_directory(EVAL_ROOT, args.fsq_config_snapshot, ".runtime")
        if (snapshot / "config.yaml").is_symlink() or not (snapshot / "config.yaml").is_file():
            raise ValueError("Provider snapshot must contain a regular config.yaml")
        if set(p.name for p in snapshot.iterdir()) - {"config.yaml", "auth"}:
            raise ValueError("Share only config.yaml + auth, not the entire user home")
        for path in snapshot.rglob("*"):
            if path.is_symlink() or not path.resolve().is_relative_to(snapshot):
                raise ValueError("Provider snapshot links may not escape staging")
    if args.guest_bootstrap:
        contained_output(EVAL_ROOT, args.guest_bootstrap)
        if len({case["domain"] for case in report["selected"]}) != 1:
            raise ValueError("An explicit custom bootstrap is restricted to one original app domain")
    if args.notepad_artifact:
        if args.guest_bootstrap and any(case["domain"] == "notepad" for case in report["selected"]):
            raise ValueError("Pinned Notepad preparation cannot be combined with an arbitrary bootstrap")
        report["notepad_artifact"] = load_artifact(args.notepad_artifact)
    if args.chrome_artifact:
        report["chrome_artifact"] = load_chrome_artifact(args.chrome_artifact)
    if getattr(args, "download_calculator", False) or getattr(args, "calculator_artifact", None):
        if args.diagnose_applications or {case["domain"] for case in report["selected"]} != {"windows_calc"}:
            raise ValueError("Calculator provisioning options require Calculator-only execution, not inventory diagnostics")
        if getattr(args, "download_calculator", False):
            args.calculator_artifact = download_calculator_artifact(accept_package_agreements=getattr(args, "accept_calculator_package_agreements", False))
        report["calculator_artifact"] = load_calculator_artifact(args.calculator_artifact)
    if args.asset_cache:
        auxiliary_directory(EVAL_ROOT, args.asset_cache, ".cache")
    report["runtime"] = {
        "python": str(args.runtime_python),
        "base": str(args.python_base),
        "site_packages": [str(path) for path in args.site_packages],
        "optional_site_packages": [str(path) for path in args.optional_site_packages],
    }


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        # No raw exception text (provider/server responses may contain credentials).
        print(json.dumps({"status": "blocked", "error": error_evidence(error, "runtime.preparation")}))
        sys.exit(2)
