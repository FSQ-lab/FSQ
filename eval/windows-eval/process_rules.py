# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest-only PID-verified implementation of the reference VLC close operation."""

from __future__ import annotations

import subprocess
from pathlib import Path

from rule_support import BlockedRule, optional


def supported(command):
    return isinstance(command, list) and [part.lower() for part in command] == ["powershell", "-command", "stop-process", "-name", "vlc"]


def stop_vlc(command, guard):
    guard()
    if not supported(command):
        raise BlockedRule("standalone_Stop-Process_is_not_a_Windows_executable", "environment")
    psutil = optional("psutil")
    verified = []
    for process in psutil.process_iter():
        try:
            if process.name().lower() != "vlc.exe":
                continue
            owner = process.username().rsplit("\\", 1)[-1].lower()
            if owner != "wdagutilityaccount" or Path(process.exe()).name.lower() != "vlc.exe":
                raise BlockedRule("guest_process_ownership_unverified", "protocol")
            verified.append((process.pid, process.create_time()))
        except psutil.NoSuchProcess:
            continue
    for pid, created in verified:
        try:
            current = psutil.Process(pid)
            if current.create_time() != created or current.name().lower() != "vlc.exe" or current.username().rsplit("\\", 1)[-1].lower() != "wdagutilityaccount":
                raise BlockedRule("guest_PID_identity_changed", "protocol")
            # Only an explicitly revalidated guest PID is terminated; never execute -Name.
            subprocess.run(["powershell.exe", "-NoProfile", "-Command", f"Stop-Process -Id {int(pid)}"], check=True, capture_output=True, timeout=30)
        except psutil.NoSuchProcess:
            continue
