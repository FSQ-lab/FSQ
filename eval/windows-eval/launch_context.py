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
_BLOCKING_POST_LAUNCH_STEPS = {"execute", "chrome_close_tabs"}
_PROTOCOL_URI_PREFIXES = ("ms-",)


def _is_protocol_uri(token: str) -> bool:
    lowered = token.casefold()
    return any(lowered.startswith(prefix) for prefix in _PROTOCOL_URI_PREFIXES) and ":" in lowered


def _parse_generic_launch_command(command):
    """Return (executable, args) for a generic launch command, or None if not handoff-eligible."""
    if isinstance(command, str):
        tokens = command.split()
    elif isinstance(command, list):
        if not command or any(not isinstance(token, str) or "\0" in token for token in command):
            return None
        tokens = list(command)
    else:
        return None
    if not tokens:
        return None
    head = ntpath.basename(tokens[0]).casefold()
    if head == "socat":
        return None
    if head in {"cmd", "cmd.exe"} and len(tokens) >= 3 and tokens[1].casefold() == "/c":
        tokens = " ".join(tokens[2:]).split()
        if not tokens:
            return None
        head = ntpath.basename(tokens[0]).casefold()
    if head == "start":
        tokens = tokens[1:]
        if not tokens:
            return None
    if _is_protocol_uri(tokens[0]):
        return None
    return tokens[0], tokens[1:]


def generic_launch_handoff(config, *, case_sha256):
    """Build a generic FSQ launch handoff and filtered setup steps for non-browser desktop apps.

    Hands off target app launch/open to FSQ whenever there is a single target app launch/open
    step and no subsequent step requires the app window to already be running (such as execute
    or chrome_close_tabs). Preserves all data-preparation steps (download, create_folder,
    command, socat, etc.).
    """
    steps = list(config.get("config", []) or [])
    target_indices = []
    extracted_args = []
    for index, step in enumerate(steps):
        kind = step.get("type")
        params = step.get("parameters", {})
        if kind == "launch":
            if _is_socat_launch(step):
                continue
            parsed = _parse_generic_launch_command(params.get("command"))
            if parsed is None:
                return None, steps
            target_indices.append(index)
            extracted_args.append(parsed[1])
        elif kind == "open":
            path = params.get("path")
            if not isinstance(path, str) or not path or "\0" in path:
                return None, steps
            target_indices.append(index)
            extracted_args.append([] if path.casefold().endswith(".exe") else [path])
    if len(target_indices) != 1:
        return None, steps
    launch_idx = target_indices[0]
    if any(step.get("type") in _BLOCKING_POST_LAUNCH_STEPS for step in steps[launch_idx + 1 :]):
        return None, steps
    filtered = []
    for index, step in enumerate(steps):
        if index == launch_idx:
            continue
        if index > launch_idx and step.get("type") in {"sleep", "activate_window"}:
            continue
        filtered.append(step)
    context = {
        "policy": LAUNCH_POLICY,
        "source_case_id": config["id"],
        "source_sha256": case_sha256,
        "source_setup_index": launch_idx,
        "fsq_launch_args": extracted_args[0],
        "setup_launch_deferred": True,
    }
    return context, filtered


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
    """Collect Edge launch arguments and URLs from setup steps for Quick Test handoff."""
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
    launch_urls = []
    for _, _, args in matches:
        for token in args:
            if token not in seen:
                seen.add(token)
                merged_args.append(token)
                if token.lower().startswith(("http://", "https://")):
                    launch_urls.append(token)
    return {
        "policy": LAUNCH_POLICY,
        "source_case_id": config["id"],
        "source_sha256": case_sha256,
        "source_setup_indices": [index for index, _, _ in matches],
        "original_commands": [command for _, command, _ in matches],
        "fsq_launch_args": merged_args,
        "launch_urls": launch_urls,
    }


def filter_msedge_setup_steps(steps):
    """Return setup steps with Edge app launches omitted so FSQ owns launching Edge."""
    filtered = []
    for step in steps or []:
        if step.get("type") == "launch" and extract_msedge_launch_args(step.get("parameters", {}).get("command")) is not None:
            continue
        filtered.append(step)
    return filtered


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


def _is_socat_launch(step):
    command = step.get("parameters", {}).get("command") if step.get("type") == "launch" else None
    return isinstance(command, list) and bool(command) and command[0] == "socat"


def _is_chrome_activate_window(step):
    if step.get("type") != "activate_window":
        return False
    name = str(step.get("parameters", {}).get("window_name", "")).strip().lower()
    return "chrome" in name


def _is_maximize_execute(step):
    if step.get("type") != "execute":
        return False
    command = step.get("parameters", {}).get("command")
    if not isinstance(command, list) or len(command) < 3 or str(command[0]).lower() not in {"python", "python3"} or command[1] != "-c":
        return False
    script = str(command[2]).lower().replace('"', "'")
    return "pyautogui.hotkey('alt', 'f10')" in script or "pyautogui.hotkey('alt','f10')" in script


LIVE_BROWSER_RESULT_TYPES = frozenset(
    {
        "open_tabs_info",
        "page_info",
        "active_tab_url_parse",
        "active_tab_info",
        "url_dashPart",
        "pdf_from_url",
    }
)


def _requires_live_chrome_for_evaluation(config):
    if not isinstance(config, dict):
        return False
    evaluator = config.get("evaluator")
    if not isinstance(evaluator, dict):
        return False
    entries = []
    for field in ("result", "expected"):
        value = evaluator.get(field)
        if isinstance(value, list):
            entries.extend(value)
        elif isinstance(value, dict):
            entries.append(value)
    return any(isinstance(entry, dict) and entry.get("type") in LIVE_BROWSER_RESULT_TYPES for entry in entries)


def _chrome_setup_handoff_plan(steps, *, config=None):
    """Return (can_defer_launch, urls_to_open, extra_flags) for Chrome setup steps.

    Chrome setup launch can be handed off to FSQ when the evaluator does not
    require Chrome to remain open after FSQ exits (e.g. live UIA/CDP queries)
    and every step after the Chrome launch is only socat forwarding,
    chrome_open_tabs, Chrome activate_window, window-maximize execute (alt+f10),
    or sleep.
    """
    if _requires_live_chrome_for_evaluation(config):
        return False, [], []
    steps = list(steps or [])
    launch_indices = [index for index, step in enumerate(steps) if step.get("type") == "launch" and is_chrome_command(step.get("parameters", {}).get("command"))]
    if len(launch_indices) != 1:
        return False, [], []
    launch_idx = launch_indices[0]
    urls = []
    extra_flags = []
    for step in steps[launch_idx + 1 :]:
        kind = step.get("type")
        if _is_socat_launch(step) or kind == "sleep" or _is_chrome_activate_window(step):
            continue
        if _is_maximize_execute(step):
            if "--start-maximized" not in extra_flags:
                extra_flags.append("--start-maximized")
            continue
        if kind == "chrome_open_tabs":
            tab_urls = step.get("parameters", {}).get("urls_to_open")
            if not isinstance(tab_urls, list) or any(not isinstance(u, str) or not u or "\0" in u for u in tab_urls):
                return False, [], []
            urls.extend(tab_urls)
            continue
        return False, [], []
    return True, urls, extra_flags


def filter_chrome_setup_steps(steps, *, config=None):
    """Omit Chrome launch (and handed-off chrome_open_tabs/activate/maximize/sleep) when FSQ owns launching Chrome."""
    steps = list(steps or [])
    can_defer, _, _ = _chrome_setup_handoff_plan(steps, config=config)
    if not can_defer:
        return steps
    filtered = []
    seen_chrome_launch = False
    for step in steps:
        kind = step.get("type")
        if kind == "launch" and is_chrome_command(step.get("parameters", {}).get("command")):
            seen_chrome_launch = True
            continue
        if seen_chrome_launch and (kind in {"chrome_open_tabs", "sleep"} or _is_chrome_activate_window(step) or _is_maximize_execute(step)):
            continue
        filtered.append(step)
    return filtered


def filter_calc_setup_steps(steps):
    """Omit Calc document open (and trailing sleep) so FSQ owns opening the workbook once."""
    steps = list(steps or [])
    filtered = []
    seen_open = False
    for step in steps:
        kind = step.get("type")
        if kind == "open":
            seen_open = True
            continue
        if seen_open and kind == "sleep":
            continue
        filtered.append(step)
    return filtered


def filter_setup_steps(domain, steps, *, config=None):
    """Filter setup steps whose target app launch/open is handed off to FSQ."""
    if domain == "msedge":
        return filter_msedge_setup_steps(steps)
    if domain == "chrome":
        return filter_chrome_setup_steps(steps, config=config)
    if domain == "libreoffice_calc":
        return filter_calc_setup_steps(steps)
    _, filtered = generic_launch_handoff(config if config is not None else {"id": "", "config": steps}, case_sha256="")
    return filtered


def chrome_launch_context(config, *, profile_directory, case_sha256):
    steps = config.get("config", [])
    commands = [(index, step["parameters"]["command"]) for index, step in enumerate(steps) if step.get("type") == "launch" and is_chrome_command(step.get("parameters", {}).get("command"))]
    if len(commands) != 1:
        raise BlockedRule("chrome_target_launch_missing_or_ambiguous")
    index, original = commands[0]
    effective = normalize_launch_command(original, chrome_profile=Path(profile_directory))
    can_defer, launch_urls, extra_flags = _chrome_setup_handoff_plan(steps, config=config)
    fsq_launch_args = list(effective[1:])
    if can_defer:
        for flag in extra_flags:
            if flag not in fsq_launch_args:
                fsq_launch_args.append(flag)
        if launch_urls:
            fsq_launch_args.extend(launch_urls)
    elif "--no-startup-window" not in fsq_launch_args:
        # Setup already launched and mutated Chrome; prevent FSQ's launch_app from opening an extra blank New Tab window.
        fsq_launch_args.append("--no-startup-window")
    return {
        "policy": LAUNCH_POLICY,
        "source_case_id": config["id"],
        "source_sha256": case_sha256,
        "source_setup_index": index,
        "original_command": list(original),
        "effective_setup_command": effective,
        "fsq_launch_args": fsq_launch_args,
        "launch_urls": launch_urls if can_defer else [],
        "setup_launch_deferred": can_defer,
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
