# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Share original case launch/document arguments with Quick Test."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path

from rule_support import BlockedRule

LAUNCH_POLICY = "waa_target_launch_args/v1"
CHROME_NAMES = {"google-chrome", "chrome", "chrome.exe"}
EDGE_NAMES = {"msedge", "msedge.exe"}


def is_chrome_command(command):
    return isinstance(command, list) and bool(command) and isinstance(command[0], str) and ntpath.basename(command[0]).casefold() in CHROME_NAMES


def extract_msedge_launch_args(command):
    """Return Edge CLI arguments from a case launch command, or None if not an Edge launch."""
    if not isinstance(command, list) or not command or any(not isinstance(token, str) or "\0" in token for token in command):
        return None
    head = ntpath.basename(command[0]).casefold()
    if head in EDGE_NAMES:
        return list(command[1:])
    if head == "start" and len(command) >= 2 and ntpath.basename(command[1]).casefold() in EDGE_NAMES:
        return list(command[2:])
    if head in {"cmd", "cmd.exe"} and len(command) >= 3 and command[1].casefold() == "/c":
        parts = " ".join(command[2:]).split()
        if parts and parts[0].casefold() == "start":
            parts = parts[1:]
        if parts and ntpath.basename(parts[0]).casefold() in EDGE_NAMES:
            return parts[1:]
    return None


def msedge_launch_context(config, *, case_sha256):
    """Collect Edge launch arguments from setup steps for Quick Test handoff."""
    matches = []
    for index, step in enumerate(config.get("config", [])):
        if step.get("type") != "launch":
            continue
        command = step.get("parameters", {}).get("command")
        args = extract_msedge_launch_args(command)
        if args is not None:
            matches.append((index, list(command), args))
    if not matches:
        return None
    merged_args = []
    seen = set()
    for _, _, args in matches:
        for token in args:
            if token not in seen:
                seen.add(token)
                merged_args.append(token)
    if not merged_args:
        return None
    return {
        "policy": LAUNCH_POLICY,
        "source_case_id": config["id"],
        "source_sha256": case_sha256,
        "source_setup_indices": [index for index, _, _ in matches],
        "original_commands": [command for _, command, _ in matches],
        "fsq_launch_args": merged_args,
    }


def normalize_launch_command(command, *, chrome_profile: Path | None = None):
    if not isinstance(command, list):
        return command
    if not command or any(not isinstance(token, str) or "\0" in token for token in command):
        raise BlockedRule("invalid_launch_command_tokens")
    normalized = ["chrome" if token == "google-chrome" else os.path.expanduser(token) if token.startswith("~/") else token for token in command]
    if is_chrome_command(normalized) and chrome_profile is not None:
        profiles = []
        for index, token in enumerate(normalized[1:], 1):
            key, separator, value = token.partition("=")
            if key.casefold() == "--user-data-dir":
                if not separator:
                    if index + 1 >= len(normalized):
                        raise BlockedRule("chrome_profile_argument_missing")
                    value = normalized[index + 1]
                profiles.append(value)
        expected = ntpath.normcase(ntpath.normpath(str(chrome_profile)))
        if any(ntpath.normcase(ntpath.normpath(value)) != expected for value in profiles):
            raise BlockedRule("case_chrome_profile_conflicts_with_prepared_environment")
        if not profiles:
            normalized.append("--user-data-dir=" + str(chrome_profile))
        normalized += ["--no-first-run", "--no-default-browser-check"]
    return normalized


def chrome_launch_context(config, *, profile_directory, case_sha256):
    commands = [
        (index, step["parameters"]["command"]) for index, step in enumerate(config.get("config", [])) if step.get("type") == "launch" and is_chrome_command(step.get("parameters", {}).get("command"))
    ]
    if len(commands) != 1:
        raise BlockedRule("chrome_target_launch_missing_or_ambiguous")
    index, original = commands[0]
    effective = normalize_launch_command(original, chrome_profile=Path(profile_directory))
    return {
        "policy": LAUNCH_POLICY,
        "source_case_id": config["id"],
        "source_sha256": case_sha256,
        "source_setup_index": index,
        "original_command": list(original),
        "effective_setup_command": effective,
        "fsq_launch_args": list(effective[1:]),
    }


def calc_launch_context(config, *, case_sha256):
    """Only the single downloaded/opened XLSX is a supported retained handoff."""
    steps = config.get("config", [])
    opened = [(index, step.get("parameters", {}).get("path")) for index, step in enumerate(steps) if step.get("type") == "open"]
    if len(opened) != 1 or any(step.get("type") == "launch" for step in steps):
        raise BlockedRule("calc_document_missing_or_ambiguous")
    index, document = opened[0]
    roots = (r"C:\Users\Docker\Downloads", r"C:\Users\WDAGUtilityAccount\Downloads")
    if (
        not isinstance(document, str)
        or any(ord(char) < 32 or char in '<>"|?*' for char in document)
        or ntpath.dirname(document).casefold() not in {root.casefold() for root in roots}
        or ntpath.splitext(document)[1].casefold() != ".xlsx"
        or ":" in document[2:]
        or ntpath.normpath(document) != document
    ):
        raise BlockedRule("calc_document_path_invalid")
    downloads = [
        (position, item)
        for position, step in enumerate(steps)
        if step.get("type") == "download"
        for item in step.get("parameters", {}).get("files", [])
        if isinstance(item.get("path"), str) and ntpath.normcase(item["path"]) == ntpath.normcase(document)
    ]
    if len(downloads) != 1 or downloads[0][0] >= index or not isinstance(downloads[0][1].get("url"), str) or not downloads[0][1]["url"].startswith("https://"):
        raise BlockedRule("calc_document_download_missing_or_ambiguous")
    return {
        "policy": "waa_opened_calc_workbook/v1",
        "source_case_id": config["id"],
        "source_sha256": case_sha256,
        "source_setup_index": index,
        "document_path": document,
        "fsq_launch_args": [document],
    }
