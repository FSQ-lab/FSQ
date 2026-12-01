# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Bounded projection of public FSQ machine records, never arbitrary output text."""

from __future__ import annotations

import json
import re
from pathlib import PureWindowsPath

CODES = {
    "quick_test.insufficient",
    "quick_test.application_missing",
    "quick_test.application_not_found",
    "quick_test.application_ambiguous",
    "quick_test.invalid_web_address",
    "quick_test.discovery_failed",
    "quick_test.inference_failed",
    "quick_test.prerequisites",
    "quick_test.workspace_conflict",
    "quick_test.persistence_failed",
    "workspace.not_initialized",
    "case.goal_invalid",
    "case.invalid",
    "configuration.invalid",
    "provider.unavailable",
    "environment.unavailable",
    "run.execution_failed",
    "run.cancelled",
    "run.metadata_invalid",
    "run.id_conflict",
    "internal.error",
}
CATEGORIES = {"workspace_configuration", "request_validation", "configuration", "unavailable", "internal"}
STATUSES = {"success", "error", "running", "completed", "failed", "cancelled", "inconclusive", "not_started", "unknown"}
STAGES = {"sufficiency", "discovery", "prepare", "preparation", "runtime", "provider", "execution", "persistence", "validation", "application", "platform", "workspace"}
NUMERIC = {"http_status", "last_http_status", "exit_code", "errno", "winerror", "poll_attempts", "elapsed_seconds", "target_count"}


def candidate_diagnostics(candidates):
    projected = []
    for candidate in candidates[:8]:
        if not isinstance(candidate, dict):
            continue
        item = {}
        label = candidate.get("label")
        if (
            isinstance(label, str)
            and 0 < len(label) <= 160
            and all(char.isalnum() or char in " ._()+-&" for char in label)
            and not re.search(r"\b(?:bearer|token|password|secret|api[_ -]?key)\b", label, re.IGNORECASE)
        ):
            item["label"] = label
        identifier = candidate.get("candidate_id")
        if isinstance(identifier, str) and re.fullmatch(r"windows:[1-9]\d{0,7}", identifier):
            item["candidate_id"] = identifier
        path = candidate.get("app_path")
        if isinstance(path, str) and len(path) <= 512 and not any(ord(char) < 32 or ord(char) == 127 or char in '<>"|?*' for char in path):
            windows_path = PureWindowsPath(path)
            if windows_path.is_absolute() and re.fullmatch(r"[a-zA-Z]:", windows_path.drive) and windows_path.suffix.lower() == ".exe":
                item["app_path"] = path
        if item:
            projected.append(item)
    return projected


def action(code):
    if code in {"quick_test.application_missing", "quick_test.application_not_found", "quick_test.application_ambiguous"}:
        return "Verify the original application's guest inventory/discovery facts; do not alter the benchmark instruction."
    if code == "quick_test.insufficient":
        return "The public CLI rejected the unchanged goal; retain the original case and report this contract blocker, not an inferred score."
    if code in {"provider.unavailable", "quick_test.inference_failed"}:
        return "Verify the existing guest provider/auth and network readiness without exposing credentials or installing packages."
    if code in {"configuration.invalid", "quick_test.prerequisites", "environment.unavailable"}:
        return "Verify guest runtime/config mappings and required application availability using the recorded stable error code."
    return "Inspect the public CLI operation/status/code and numeric diagnostics; retain the unchanged case and do not infer success."


def project(text, limit=1024 * 1024):
    if len(text.encode("utf-8")) > limit:
        return {"parse_status": "oversize", "action": "CLI output exceeded the bounded parser; raw text is retained only in the disposable guest."}
    try:
        records = [json.loads(text)]
    except ValueError:
        records = []
        for line in text.splitlines():
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    terminal = next((r for r in reversed(records) if isinstance(r, dict) and r.get("schema_version") == "fsq.machine/v1" and r.get("type") in {"result", "error"}), None)
    if terminal is None:
        return {"parse_status": "no_terminal", "action": "Public CLI did not produce a recognized terminal envelope; do not infer a completed run."}
    output = {"parse_status": "parsed", "schema_version": "fsq.machine/v1", "type": terminal["type"]}
    if terminal.get("operation") in {"quick-test.run", "quick-test.context"}:
        output["operation"] = terminal["operation"]
    if terminal.get("status") in STATUSES:
        output["status"] = terminal["status"]
    result = terminal.get("result")
    if isinstance(result, dict) and result.get("status") in STATUSES:
        output["result_status"] = result["status"]
    if isinstance(result, dict) and isinstance(result.get("run_id"), str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", result["run_id"]):
        output["run_id"] = result["run_id"]
    error = terminal.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        code = code if code in CODES else "unrecognized_code"
        projected = {"code": code, "action": action(code)}
        if code in {"quick_test.application_missing", "quick_test.application_not_found", "quick_test.application_ambiguous"}:
            projected["stage"] = "application_discovery"
            projected["stage_source"] = "derived_from_stable_code"
        if error.get("category") in CATEGORIES:
            projected["category"] = error["category"]
        details = error.get("details")
        if isinstance(details, dict):
            safe = {k: v for k, v in details.items() if k in NUMERIC and isinstance(v, (int, float)) and not isinstance(v, bool)}
            if isinstance(details.get("candidates"), list):
                safe["candidate_count"] = min(len(details["candidates"]), 2048)
                safe["candidates"] = candidate_diagnostics(details["candidates"])
                safe["candidates_omitted"] = max(0, len(details["candidates"]) - len(safe["candidates"]))
            if details.get("stage") in STAGES:
                safe["stage"] = details["stage"]
                projected["stage"] = details["stage"]
            if safe:
                projected["details"] = safe
        output["error"] = projected
    return output
