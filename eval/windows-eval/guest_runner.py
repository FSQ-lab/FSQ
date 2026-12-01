# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest-only native setup -> public FSQ CLI -> evaluation-owned scoring."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import site
import subprocess
import sys
import time
from pathlib import Path

from cli_evidence import project as project_cli
from fsq_evidence import export_run_evidence
from goal_context import build_goal_context
from guest_readiness import check_guest_readiness
from native_rules import BlockedRule, NativeEnvironment, case_coverage, evaluate, require_guest
from waa_eval import sha256
from wsb_driver import fsq_command

EXCHANGE = Path(r"C:\waa_exchange")
SCRATCH = Path(r"C:\Users\WDAGUtilityAccount\waa_work")
CASES = Path(r"C:\waa_cases")
PYTHON = r"C:\waa_python\python.exe"
DLL_HANDLES = []


def existing_application_directories(program_files):
    candidates = [program_files / "Google" / "Chrome" / "Application"]
    return [str(path) for path in candidates if (path / "chrome.exe").is_file()]


def guest_user_document(normalized):
    return {"version": 3, "provider": normalized["provider"], "workspaces": []}


def stage_guest_configuration(snapshot, destination):
    import yaml

    from fsq_agent.config import load_user_provider_config

    destination.mkdir(exist_ok=True)
    shutil.copy2(snapshot / "config.yaml", destination / "config.yaml")
    if (snapshot / "auth").is_dir():
        shutil.copytree(snapshot / "auth", destination / "auth", dirs_exist_ok=True)
    provider = load_user_provider_config(destination)
    document = guest_user_document(provider.model_dump(mode="json"))
    (destination / "config.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def preserve_notepad_text(config, environment, exchange):
    if config.get("related_apps") != ["notepad"]:
        return []
    evidence = []
    directory = exchange / "artifacts"
    for role in ("result", "expected"):
        getters = config["evaluator"].get(role, [])
        getters = getters if isinstance(getters, list) else [getters]
        for index, getter in enumerate(getters):
            if not getter or getter["type"] not in {"vm_file", "cloud_file"} or not isinstance(getter.get("dest"), str):
                continue
            source = environment.cache_file(getter["dest"])
            if source.suffix.lower() != ".txt":
                continue
            record = {"role": role, "index": index, "name": source.name}
            if source.is_symlink():
                record["status"] = "unsafe_source"
            elif not source.is_file():
                record["status"] = "not_cached"
            elif source.stat().st_size > 1024 * 1024:
                record["status"] = "evidence_size_limit"
            else:
                directory.mkdir(exist_ok=True)
                target = directory / f"{role}-{index}-{source.name}"
                shutil.copyfile(source, target)
                record.update({"status": "preserved", "path": str(target.relative_to(exchange)), "sha256": sha256(target), "bytes": target.stat().st_size})
            evidence.append(record)
    return evidence


def application_diagnostics(inventory, catalogue):
    files = []
    for entry in catalogue:
        if entry.id != "notepad":
            continue
        for raw in entry.path_candidates:
            path = Path(os.path.expandvars(raw))
            files.append({"path": str(path), "exists": path.exists(), "is_file": path.is_file()})
    candidates = [{"label": item.label, "identity": item.identity, "app_path": str(item.app_path) if item.app_path else None} for item in inventory.candidates]
    return {
        "status": "diagnosed" if inventory.status == "complete" else "blocked_discovery",
        "score": None,
        "inventory_status": inventory.status,
        "inventory_code": inventory.code,
        "notepad_files": files,
        "candidates": candidates,
    }


def configure_runtime(spec):
    for folder in spec["guest_sites"]:
        site.addsitedir(folder)
    sys.path.insert(0, r"C:\fsq_source")
    dlls = [r"C:\waa_python", r"C:\waa_dlls"]
    dlls += [str(Path(p) / name) for p in spec["guest_sites"] for name in ("pywin32_system32", "Pythonwin")]
    for folder in dlls:
        if Path(folder).is_dir():
            DLL_HANDLES.append(os.add_dll_directory(folder))
    # Initialize generic Windows FSQ dependencies in CLI/JSON Python subprocesses.
    source = (
        "# Copyright (c) Microsoft Corporation.\n"
        "# Licensed under the MIT License.\n"
        "import os, site\n"
        f"for path in {spec['guest_sites']!r}:\n"
        "    site.addsitedir(path)\n"
        "DLL_HANDLES = []\n"
        f"for path in {dlls!r}:\n"
        "    if os.path.isdir(path):\n"
        "        DLL_HANDLES.append(os.add_dll_directory(path))\n"
        "try:\n"
        "    import comtypes.client, comtypes.gen\n"
        "except ImportError:\n"
        "    pass\n"
        "else:\n"
        "    import pathlib\n"
        "    cache = pathlib.Path(os.environ['TEMP']) / 'waa_comtypes_cache'\n"
        "    cache.mkdir(parents=True, exist_ok=True)\n"
        "    comtypes.client.gen_dir = str(cache)\n"
        "    comtypes.gen.__path__.append(str(cache))\n"
    )
    (SCRATCH / "sitecustomize.py").write_text(source, encoding="utf-8")
    os.environ["PYTHONPATH"] = os.pathsep.join([str(SCRATCH), r"C:\fsq_source", *spec["guest_sites"]])
    application_dirs = existing_application_directories(Path(os.environ["ProgramFiles"]))
    os.environ["PATH"] = os.pathsep.join([r"C:\waa_python", *dlls, *application_dirs, os.environ["PATH"]])
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PYTHONUTF8"] = "1"
    try:
        import comtypes.client
        import comtypes.gen
    except ImportError:
        pass
    else:
        cache = SCRATCH / "comtypes_cache"
        cache.mkdir(exist_ok=True)
        comtypes.client.gen_dir = str(cache)
        comtypes.gen.__path__.append(str(cache))


def run_case(spec):
    require_guest()
    coverage = None
    baseline = {}
    stage = "source_identity"
    try:
        path = CASES / spec["case_relative"]
        if not path.resolve().is_relative_to(CASES.resolve()) or sha256(path) != spec["case_sha256"]:
            raise ValueError("Original case identity mismatch")
        config = json.loads(path.read_bytes())
        coverage = case_coverage(config)
        if not coverage["fully_supported"] and not spec.get("diagnose_applications"):
            return {"status": "blocked_rule", "score": None, "errors": coverage["gaps"], "coverage": coverage}
        SCRATCH.mkdir(exist_ok=False)
        stage = "fsq_runtime"
        configure_runtime(spec)
        import fsq_agent

        if Path(fsq_agent.__file__).resolve() != Path(r"C:\fsq_source\fsq_agent\__init__.py").resolve():
            raise ValueError("FSQ checkout identity mismatch")
        for relative, expected in spec["fsq_sources"].items():
            if sha256(Path(r"C:\fsq_source") / relative) != expected:
                raise ValueError("FSQ checkout changed")
        stage = "guest_readiness"
        baseline["guest_readiness"] = check_guest_readiness(EXCHANGE / "guest-readiness.png")
        if spec.get("diagnose_applications"):
            from fsq_agent.config import load_windows_application_catalogue
            from fsq_agent.environments import PlatformRuntimeService

            stage = "application_diagnostics"
            catalogue = load_windows_application_catalogue()
            inventory = PlatformRuntimeService().list_applications(platform="windows", windows_catalogue=catalogue, force_refresh=True)
            return {**application_diagnostics(inventory, catalogue), **baseline}
        stage = "goal_context"
        baseline["goal_context"] = build_goal_context(config)
        stage = "fsq_config_staging"
        destination = Path.home() / ".fsq"
        stage_guest_configuration(Path(r"C:\fsq_config"), destination)
        stage = "guest_baseline"
        if spec.get("bootstrap"):
            subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", spec["bootstrap"]], cwd=SCRATCH, timeout=600, check=True)
            if (EXCHANGE / "application-baseline.json").is_file():
                baseline["applications"] = [json.loads((EXCHANGE / "application-baseline.json").read_text(encoding="utf-8-sig"))]
        if not Path(r"C:\Users\Docker\Documents").samefile(Path.home() / "Documents"):
            raise BlockedRule("guest_Docker_profile_alias_missing")
        reference_assets = Path(r"C:\waa_reference_assets") if spec.get("reference_seed_sha256") else None
        if reference_assets and sha256(reference_assets / "history_empty.sqlite") != spec["reference_seed_sha256"]:
            raise ValueError("Reference history seed identity mismatch")
        environment = NativeEnvironment(
            SCRATCH / "cache", assets=Path(r"C:\waa_assets") if spec["has_assets"] else None, allow_downloads=spec["allow_case_downloads"], reference_assets=reference_assets
        )
        stage = "native_setup"
        environment.setup(config.get("config", []))
        time.sleep(5)  # Reference setup settling interval.
        stage = "fsq_public_cli"
        out, err = SCRATCH / "fsq-stdout.json", SCRATCH / "fsq-stderr.log"
        with out.open("w", encoding="utf-8") as stdout, err.open("w", encoding="utf-8") as stderr:
            cli = subprocess.run(fsq_command(PYTHON, baseline["goal_context"]["submitted_goal"]), cwd=SCRATCH, stdout=stdout, stderr=stderr, timeout=spec["fsq_timeout"], check=False)
        cli_record = (
            project_cli(out.read_text(encoding="utf-8-sig"))
            if out.stat().st_size <= 1024 * 1024
            else {"parse_status": "oversize", "action": "CLI output exceeded bounded parsing; raw text remains guest-only."}
        )
        stage = "fsq_evidence_export"
        exported = export_run_evidence(PYTHON, cli_record.get("run_id"), Path.home() / ".fsq" / "quick-test", EXCHANGE)
        stage = "native_evaluate"
        result = evaluate(config["evaluator"], environment)
        result["evidence_files"] = preserve_notepad_text(config, environment, EXCHANGE)
        result["fsq_evidence"] = exported
        result.update(baseline)
        result.update(
            {"coverage": coverage, "fsq_exit_code": cli.returncode, "fsq_terminal": cli_record, "fsq_stdout_sha256": sha256(out), "fsq_stderr_sha256": sha256(err), "metric_score": result["score"]}
        )
        if cli.returncode not in {0, 1}:
            result["metric_score"] = result["score"]
            result["status"], result["score"] = "blocked_fsq", None
        return result
    except BlockedRule as exc:
        return {
            "status": "blocked_guest",
            "score": None,
            "errors": [
                {
                    "stage": stage,
                    "reason": exc.reason,
                    "category": exc.category,
                    "action": "Provide the listed guest app/asset/library or explicit protocol facts; no automatic installation or inferred success.",
                }
            ],
            "coverage": coverage,
            **baseline,
        }
    except Exception as exc:
        error = {"stage": stage, "exception": type(exc).__name__}
        error["action"] = (
            "Check screenshot capture and UI Automation in the owned guest interactive session; host desktop state is not a readiness condition."
            if stage == "guest_readiness"
            else "Check guest runtime mappings, app associations and the recorded stage; do not replace failure with a score."
        )
        if isinstance(exc, OSError):
            error["winerror"] = getattr(exc, "winerror", None)
            error["errno"] = exc.errno
        if isinstance(exc, ModuleNotFoundError):
            error["module"] = exc.name
        return {"status": "blocked_guest", "score": None, "errors": [error], "coverage": coverage, **baseline}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path, required=True)
    args = parser.parse_args()
    require_guest()
    if args.request != EXCHANGE / "request.json":
        raise ValueError("Only owned guest exchange request accepted")
    spec = json.loads(args.request.read_bytes())
    result = run_case(spec)
    result.update({"case_sha256": spec["case_sha256"], "sandbox_id": spec["sandbox_id"]})
    temporary = EXCHANGE / "result.tmp"
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(EXCHANGE / "result.json")


if __name__ == "__main__":
    main()
