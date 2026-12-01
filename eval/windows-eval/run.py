# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Inventory or explicitly execute original WAA cases in isolated disposable guests."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from application_reports import emit_application_result
from chrome_artifact import load_chrome_artifact, provision_chrome
from diagnostics import SandboxFailure, error_evidence
from goal_context import GOAL_POLICY
from native_rules import case_coverage
from notepad_artifact import load_artifact, provision_notepad
from output_layout import auxiliary_directory, create_run_directory, save_report, update_index, write_json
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
    parser.add_argument("--baseline-label", help="Required explicit baseline description, not an equivalence assertion")
    parser.add_argument("--fsq-timeout", type=int, default=900)
    parser.add_argument("--session-timeout", type=int, default=1800)
    return parser.parse_args()


def execute_case(args, case, sources, directory: Path):
    coverage = case_coverage(case.load())
    if not coverage["fully_supported"] and not args.diagnose_applications:
        return {"status": "blocked_rule", "score": None, "errors": coverage["gaps"], "coverage": coverage, "cleanup": "no_sandbox_started"}
    packages = args.site_packages + args.optional_site_packages
    guest_sites = [rf"C:\waa_site_{i}" for i in range(len(packages))]
    examples = args.waa_repo.resolve() / "src/win-arena-container/client/evaluation_examples_windows"
    reference_seed = args.waa_repo / "src/win-arena-container/client/desktop_env/assets/history_empty.sqlite"
    request = {
        "case_relative": str(case.path.relative_to(examples)),
        "case_sha256": case.identity()["sha256"],
        "fsq_sources": sources,
        "guest_sites": guest_sites,
        "fsq_timeout": args.fsq_timeout,
        "has_assets": bool(args.asset_cache),
        "allow_case_downloads": args.allow_case_downloads,
        "reference_seed_sha256": sha256(reference_seed) if reference_seed.is_file() else None,
        "bootstrap": r"C:\waa_bootstrap\bootstrap.ps1" if args.guest_bootstrap else None,
        "diagnose_applications": args.diagnose_applications,
    }
    (directory / "compatibility.ps1").write_text(COMPATIBILITY, encoding="utf-8")
    process = None
    lifecycle = {"stage": "allocated", "history": [], "cleanup": "no_session_created"}

    def progress(stage):
        lifecycle["stage"] = stage
        lifecycle["history"].append(stage)
        if stage not in {"wsb.stop", "wsb.stopped"}:
            lifecycle["operation_stage"] = stage
        if stage == "wsb.created":
            lifecycle["cleanup"] = "uncertain"
        if stage == "wsb.stopped":
            lifecycle["cleanup"] = "stopped_owned_sandbox"
        write_json(directory / "lifecycle.json", lifecycle)

    session = SandboxSession(progress=progress)
    applications = []
    progress("allocated")
    request["sandbox_id"] = session.sandbox_id
    write_json(directory / "request.json", request)  # Retain owned ID even if start/stop both fail.
    with session:
        # Only the case exchange is writable. All source, runtimes and auth are read-only.
        session.share(directory, r"C:\waa_exchange", writable=True)
        session.share(examples, r"C:\waa_cases")  # JSON only; no upstream executable Python mount.
        if request["reference_seed_sha256"]:
            session.share(args.waa_repo / "src/win-arena-container/client/desktop_env/assets", r"C:\waa_reference_assets")
        session.share(FSQ_ROOT, r"C:\fsq_source")
        session.share(EVAL_ROOT, r"C:\waa_eval")
        session.share(args.python_base, r"C:\waa_python")
        session.share(args.fsq_config_snapshot, r"C:\fsq_config")
        for host, guest in zip(packages, guest_sites, strict=True):
            session.share(host, guest)
        if args.dll_dir:
            session.share(args.dll_dir, r"C:\waa_dlls")
        if args.asset_cache:
            session.share(args.asset_cache, r"C:\waa_assets")
        if args.guest_bootstrap:
            # Only a single parent-authored eval-local script, not an arbitrary host directory.
            bootstrap = directory / "bootstrap"
            bootstrap.mkdir()
            (bootstrap / "bootstrap.ps1").write_bytes(args.guest_bootstrap.read_bytes())
            session.share(bootstrap, r"C:\waa_bootstrap")
        if args.notepad_artifact:
            progress("notepad.provision")
            applications.append(provision_notepad(session, args.notepad_artifact, directory))
        if args.chrome_artifact:
            progress("chrome.provision")
            applications.append(provision_chrome(session, args.chrome_artifact, directory))
        session.connect()
        if not args.diagnose_applications:
            session.exec("powershell.exe -NoProfile -ExecutionPolicy Bypass -File C:\\waa_exchange\\compatibility.ps1", working_directory=r"C:\waa_exchange", system=True)
        command = subprocess.list2cmdline([r"C:\waa_python\python.exe", "-X", "utf8", r"C:\waa_eval\guest_runner.py", "--request", r"C:\waa_exchange\request.json"])
        try:
            progress("guest.execute")
            process = session.launch(command, working_directory=r"C:\waa_exchange")
            session.wait(directory / "result.json", process, args.session_timeout)
            result = json.loads((directory / "result.json").read_bytes())
            if result.get("case_sha256") != request["case_sha256"] or result.get("sandbox_id") != session.sandbox_id:
                raise RuntimeError("Guest terminal identity mismatch")
        finally:
            # SandboxSession stops the VM even on timeout/interrupt.
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
    result["cleanup"] = "stopped_owned_sandbox"
    if applications:
        result["applications"] = result.get("applications", []) + applications
    return result


def main():
    args = arguments()
    suite = CaseSuite(args.waa_repo, args.variant)
    selected = suite.select(smoke=args.smoke, domains=args.domain, ids=args.case_id)
    if args.diagnose_applications and (not args.execute or len(selected) != 1 or args.guest_bootstrap or args.notepad_artifact or args.chrome_artifact):
        raise ValueError("Application diagnostics requires --execute, exactly one selected case and no bootstrap")
    output = contained_output(EVAL_ROOT, args.output)
    output.mkdir(parents=True, exist_ok=True)
    mode = "diagnostics" if args.diagnose_applications else "execution" if args.execute else "inventory"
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
        "execution_goal_policy": GOAL_POLICY,
        "mode": "diagnostics" if args.diagnose_applications else "execution" if args.execute else "inventory",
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
        for index, case in enumerate(selected):
            case_dir = directory / case.domain / case.task_id
            case_dir.mkdir(parents=True)
            # Any lifecycle/timeout exception stops the suite; never touch unrelated IDs.
            result = execute_case(args, case, sources, case_dir)
            result.update({"domain": case.domain, "id": case.task_id})
            report["results"].append(result)
            write_json(case_dir / "result.json", result)
            save_report(directory, report)
            updated = update_index(output)
            if not args.diagnose_applications and (index + 1 == len(selected) or selected[index + 1].domain != case.domain):
                emit_application_result(output, updated["applications"], case.domain, sum(item.domain == case.domain for item in selected))
    except (Exception, KeyboardInterrupt) as exc:
        evidence = error_evidence(exc, "runtime.preparation" if case_dir is None else "execution")
        if case_dir is not None and (case_dir / "lifecycle.json").is_file():
            lifecycle = json.loads((case_dir / "lifecycle.json").read_bytes())
            if not isinstance(exc, SandboxFailure):
                evidence["stage"] = lifecycle.get("operation_stage", lifecycle["stage"])
                evidence["cleanup"] = lifecycle["cleanup"]
            evidence["lifecycle"] = str((case_dir / "lifecycle.json").relative_to(directory))
        report["stopped"] = {"exception": type(exc).__name__, "status": "cancelled" if isinstance(exc, KeyboardInterrupt) else "blocked", **evidence}
        report["state"] = report["stopped"]["status"]
        save_report(directory, report)
        update_index(output)
        print(json.dumps({"status": report["stopped"]["status"], "error": evidence, "evidence": str(directory)}))
        return 130 if isinstance(exc, KeyboardInterrupt) else 2
    if args.diagnose_applications:
        report["state"] = "completed"
        save_report(directory, report)
        update_index(output)
        print(json.dumps({"mode": "diagnostics", "results": report["results"], "evidence": str(directory)}))
        return 0 if all(result["status"] == "diagnosed" for result in report["results"]) else 2
    scored = [r for r in report["results"] if r["status"] == "scored"]
    report["summary"] = {
        "full_manifest_cases": len(suite.cases),
        "selected_cases": len(selected),
        "scored_cases": len(scored),
        "unscored_cases": len(selected) - len(scored),
        "rewritten_score_sum": sum(float(r["score"]) for r in scored),
        # No subset-only or FSQ-success aggregate disguised as full-suite accuracy.
        "full_suite_mean": (sum(float(r["score"]) for r in scored) / len(suite.cases) if len(scored) == len(suite.cases) else None),
    }
    report["state"] = "completed"
    save_report(directory, report)
    update_index(output)
    print(json.dumps({"summary": report["summary"], "evidence": str(directory)}))
    return 0 if len(scored) == len(selected) else 2


def validate_execution(args, inventory, report):
    if not args.confirm_isolated_desktop or not args.runtime_python or not args.python_base or not args.site_packages or not args.fsq_config_snapshot or not args.baseline_label:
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
    if args.notepad_artifact:
        if args.guest_bootstrap:
            raise ValueError("Pinned Notepad preparation cannot be combined with an arbitrary bootstrap")
        report["notepad_artifact"] = load_artifact(args.notepad_artifact)
    if args.chrome_artifact:
        report["chrome_artifact"] = load_chrome_artifact(args.chrome_artifact)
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
