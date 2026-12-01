# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Explicit benchmark application context without modifying original case JSON."""

from __future__ import annotations

import re

GOAL_POLICY = "related_apps_context_prefix/v1"
APPLICATIONS = {
    "chrome": "Google Chrome",
    "google_chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "msedge": "Microsoft Edge",
    "notepad": "Notepad",
    "file_explorer": "File Explorer",
    "libreoffice_calc": "LibreOffice Calc",
    "libreoffice_writer": "LibreOffice Writer",
    "microsoft_paint": "Microsoft Paint",
    "settings": "Windows Settings",
    "vscode": "Visual Studio Code",
    "vs_code": "Visual Studio Code",
    "vlc": "VLC media player",
    "windows_calc": "Calculator",
    "clock": "Windows Clock",
}


def build_goal_context(config):
    instruction = config["instruction"]
    related = config.get("related_apps")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("Original benchmark instruction is missing")
    if not isinstance(related, list) or not related or any(not isinstance(item, str) for item in related):
        raise ValueError("Original related_apps must be a nonempty string list")
    names = []
    for app in related:
        key = re.sub(r"[\s-]+", "_", app.strip().lower())
        if key not in APPLICATIONS:
            raise ValueError("Benchmark application has no explicit supported mapping")
        if APPLICATIONS[key] not in names:
            names.append(APPLICATIONS[key])
    if len(names) != 1:
        raise ValueError("Multiple distinct related_apps require an explicit entry-application decision")
    application = names[0]
    return {
        "policy": GOAL_POLICY,
        "related_apps": list(related),
        "target_application": application,
        "original_instruction": instruction,
        "submitted_goal": f"Target application: {application}.\n\n{instruction}",
    }
