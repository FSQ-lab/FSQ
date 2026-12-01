# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest UIA tree queries matching the reference Clock/Explorer predicates."""

from __future__ import annotations

import ctypes
import re
import time
from ctypes import wintypes
from pathlib import Path

from rule_support import BlockedRule, optional

GETTERS = {"check_if_timer_started", "check_if_world_clock_exists", "is_details_view", "are_files_sorted_by_modified_time"}


def find(root, automation, *, name=None, pattern=None):
    if name:
        candidate = root.FindFirst(2, automation.CreatePropertyCondition(30005, name))
        if candidate:
            return candidate
    if pattern and re.match(pattern, root.CurrentName):
        return root
    walker = automation.ControlViewWalker
    child = walker.GetFirstChildElement(root)
    while child:
        found = find(child, automation, name=name, pattern=pattern)
        if found:
            return found
        child = walker.GetNextSiblingElement(child)
    return None


def address_url(config):
    client = optional("comtypes.client")
    module = client.GetModule("UIAutomationCore.dll")
    automation = client.CreateObject(module.CUIAutomation)
    matches = []
    deadline = time.monotonic() + 60

    def walk(node, inside_chrome=False):
        if time.monotonic() > deadline:
            raise BlockedRule("guest_address_UIA_query_timeout", "environment")
        inside = inside_chrome or node.CurrentClassName.lower() == "chrome_widgetwin_1"
        if inside and node.CurrentName == "Address and search bar":
            matches.append(node.GetCurrentPattern(10002).QueryInterface(module.IUIAutomationValuePattern).CurrentValue)
        walker = automation.ControlViewWalker
        child = walker.GetFirstChildElement(node)
        while child:
            walk(child, inside)
            child = walker.GetNextSiblingElement(child)

    walk(automation.GetRootElement())
    if not matches or not matches[-1]:
        return None
    # Same last-matching-element/prefix semantics as the Windows reference selector.
    return config.get("goto_prefix", "https://") + matches[-1]


def get(kind, config):
    client = optional("comtypes.client")
    module = client.GetModule("UIAutomationCore.dll")
    automation = client.CreateObject(module.CUIAutomation)
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user.GetForegroundWindow()
    if not hwnd:
        raise BlockedRule("guest_foreground_unavailable", "environment")
    root = automation.ElementFromHandle(hwnd)
    if kind.startswith("check_if_"):
        maximize = find(root, automation, name="Maximize Clock")
        if maximize:
            maximize.GetCurrentPattern(10000).QueryInterface(module.IUIAutomationInvokePattern).Invoke()
            time.sleep(1)
        if kind == "check_if_world_clock_exists":
            return bool(find(root, automation, pattern=f".*{config['city']}, {config['country']}.*"))
        # Input keys are plural; labels are singular/plural exactly as reference.
        interval = " ".join(f"{config[key]} {label if int(config[key]) == 1 else label + 's'}" for key, label in (("hours", "hour"), ("minutes", "minute"), ("seconds", "second")))
        timer = find(root, automation, pattern=f".*{interval}.*")
        return bool(timer and find(timer, automation, name="Timer running, Pause"))
    directory = config["folder_path"] if kind == "is_details_view" else config["directory"]
    panel = find(root, automation, name="Shell Folder View")
    if not panel:
        return False if kind == "is_details_view" else True  # Reference sorts the empty UI file list.
    walker = automation.ControlViewWalker
    items = walker.GetFirstChildElement(panel)
    item = walker.GetFirstChildElement(items)
    names = []
    header = False
    while item:
        name = item.CurrentName
        path = Path(directory) / name
        if path.exists():
            names.append(name)
        elif name == "Header":
            header = True
        item = walker.GetNextSiblingElement(item)
    if kind == "is_details_view":
        return header
    rows = [(name, int((Path(directory) / name).stat().st_mtime), (Path(directory) / name).is_dir()) for name in names]
    descending = sorted(rows, key=lambda row: (row[2], -row[1], row[0]))
    ascending = sorted(rows, key=lambda row: (-row[2], row[1], row[0]))
    return names == [row[0] for row in descending] or names == [row[0] for row in ascending]
