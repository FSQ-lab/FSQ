# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read-only guest top-level window inventory; never probes the host desktop."""

from __future__ import annotations

import argparse
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from native_rules import require_guest
from output_layout import read_json, write_json


def failure(stage, error, **identity):
    return {"stage": stage, "exception": type(error).__name__, "winerror": getattr(error, "winerror", None), **identity}


def summarize(windows, uia_windows, matched_handles):
    visible = [row for row in windows if row.get("visible")]
    chrome = [row for row in windows if row.get("process", {}).get("name", "").casefold() == "chrome.exe"]
    uia_handles = {row["hwnd"] for row in uia_windows if row.get("hwnd")}
    return {
        "win32_top_level_count": len(windows),
        "win32_visible_count": len(visible),
        "chrome_window_count": len(chrome),
        "chrome_visible_count": sum(bool(row.get("visible")) for row in chrome),
        "chrome_visible_title_match_handles": [row["hwnd"] for row in chrome if row.get("visible") and row.get("title_matches")],
        "chrome_visible_missing_from_uia": [row["hwnd"] for row in chrome if row.get("visible") and row["hwnd"] not in uia_handles],
        "uia_current_fsq_query_handles": matched_handles,
    }


def collect_windows(title_re):
    require_guest()
    import psutil
    import win32gui
    import win32process
    from pywinauto import findwindows

    pattern = re.compile(title_re)
    errors = []
    processes = {}
    windows = []

    def process_info(pid):
        if pid not in processes:
            record = {"pid": pid}
            try:
                process = psutil.Process(pid)
                record.update(name=process.name(), executable=process.exe(), parent_pid=process.ppid(), created=process.create_time())
            except psutil.Error as error:
                record["error"] = failure("process_metadata", error, pid=pid)
            processes[pid] = record
        return processes[pid]

    def collect(hwnd, _):
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            title = win32gui.GetWindowText(hwnd)
            windows.append(
                {
                    "hwnd": hwnd,
                    "hwnd_hex": hex(hwnd),
                    "title": title,
                    "class_name": win32gui.GetClassName(hwnd),
                    "visible": bool(win32gui.IsWindowVisible(hwnd)),
                    "enabled": bool(win32gui.IsWindowEnabled(hwnd)),
                    "minimized": bool(win32gui.IsIconic(hwnd)),
                    "rectangle": list(win32gui.GetWindowRect(hwnd)),
                    "title_matches": bool(pattern.match(title)),
                    "process": process_info(pid),
                }
            )
        except Exception as error:
            errors.append(failure("win32_window", error, hwnd=hwnd))
        return True

    win32gui.EnumWindows(collect, None)
    uia_windows = []
    try:
        elements = findwindows.find_elements(top_level_only=True, backend="uia", visible_only=False)
        for element in elements:
            row = {}
            try:
                row["hwnd"] = element.handle
                row["pid"] = element.process_id
                row["title"] = element.name
                row["control_type"] = element.control_type
                row["class_name"] = element.class_name
                row["visible"] = element.visible
                row["enabled"] = element.enabled
                row["title_matches"] = bool(pattern.match(row["title"]))
            except Exception as error:
                errors.append(failure("uia_element", error, hwnd=row.get("hwnd")))
            uia_windows.append(row)
    except Exception as error:
        errors.append(failure("uia_enumeration", error))
    matched_handles = []
    try:
        matched_handles = [element.handle for element in findwindows.find_elements(top_level_only=True, backend="uia", visible_only=False, title_re=title_re, control_type="Window")]
    except Exception as error:
        errors.append(failure("uia_fsq_query", error))
    chrome_processes = []
    for process in psutil.process_iter():
        try:
            if process.name().casefold() == "chrome.exe":
                chrome_processes.append(process_info(process.pid))
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as error:
            errors.append(failure("process_name", error, pid=process.pid))
    return {
        "status": "partial" if errors or any("error" in row for row in processes.values()) else "complete",
        "window_title_re": title_re,
        "summary": summarize(windows, uia_windows, matched_handles),
        "win32_windows": windows,
        "uia_windows": uia_windows,
        "chrome_processes": chrome_processes,
        "errors": errors,
    }


def main():
    require_guest()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True, help="Existing app session request, containing read-only library shares")
    args = parser.parse_args()
    spec = read_json(args.request)
    if spec.get("domain") != "chrome" or not spec.get("sandbox_id"):
        raise ValueError("This diagnostic requires the original Chrome app session request")
    import guest_runner

    scratch = guest_runner.HOME / ("waa_window_diagnostics_" + uuid.uuid4().hex)
    scratch.mkdir(exist_ok=False)
    guest_runner.SCRATCH = scratch
    guest_runner.configure_runtime(spec)
    from fsq_agent.config import load_windows_application_catalogue

    chrome = next(app for app in load_windows_application_catalogue() if app.id == "chrome")
    if not chrome.window_title_re:
        raise ValueError("Chrome window title rule is not configured")
    output = Path(r"C:\waa_window_diagnostics")
    result = collect_windows(chrome.window_title_re)
    result.update(
        captured_at=datetime.now(UTC).isoformat(),
        sandbox_id=spec["sandbox_id"],
        diagnostic_pid=os.getpid(),
        target_path_candidates=list(chrome.path_candidates),
        read_only=True,
    )
    write_json(output / "window-inventory.json", result)


if __name__ == "__main__":
    main()
