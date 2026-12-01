# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guest-only Windows facts corresponding to the recorded reference getters."""

from __future__ import annotations

import ctypes
import json
from ctypes import wintypes
from pathlib import Path

from rule_support import BlockedRule

GETTERS = {
    "vm_active_window_title",
    "is_file_hidden",
    "is_file_saved_desktop",
    "vlc_config",
    "system_timezone",
    "desktop_background",
    "storage_sense_run_frequency",
    "system_notifications",
    "night_light_state",
    "validate_pwa_installed",
    "vm_wallpaper",
}


def registry(path, name, missing=None):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except FileNotFoundError:
        return missing


def get(kind, config, env):
    if kind == "validate_pwa_installed":
        output = env.command(["powershell.exe", "-NoProfile", "-Command", "Get-AppxPackage | Select-Object Name,PackageFullName | ConvertTo-Json"]).stdout
        if output and any("pwabuilder" in entry["Name"].lower() for entry in json.loads(output)):
            return "app_installed"
        return "app_not_installed"
    if kind == "vm_wallpaper":
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.LPVOID, wintypes.UINT]
        name = ctypes.create_unicode_buffer(260)
        if not user.SystemParametersInfoW(0x73, 260, name, 0) or not name.value:
            raise BlockedRule("guest_wallpaper_unavailable", "environment")
        target = env.cache_file(config["dest"])
        target.write_bytes(Path(name.value).read_bytes())
        return str(target)
    if kind == "is_file_saved_desktop":
        path = env.home / "Desktop" / config["filename"]
        if not path.is_file():
            return "false"
        # WAA response.text for text/plain carries the Flask UTF-8 charset.
        content = path.read_bytes().decode("utf-8", errors="replace")
        return "true" if config["textcontent"] in content else "false"
    if kind == "vlc_config":
        source = env.home / "AppData/Roaming/vlc/vlcrc"
        cached = env.cache_file(config["dest"])
        cached.write_bytes(source.read_bytes())
        return str(cached)
    if kind == "is_file_hidden":
        user = ctypes.WinDLL("kernel32", use_last_error=True)
        user.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
        user.GetFileAttributesW.restype = wintypes.DWORD
        flags = user.GetFileAttributesW(config["file_path"])
        if flags == 0xFFFFFFFF:
            raise BlockedRule("guest_file_attributes_unavailable", "environment")
        return "true" if flags & 2 else "false"
    if kind == "vm_active_window_title":
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user.GetForegroundWindow()
        user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        text = ctypes.create_unicode_buffer(32768)
        user.GetWindowTextW(hwnd, text, len(text))
        return text.value.strip()
    if kind == "system_timezone":
        data = json.loads(env.command(["powershell.exe", "-NoProfile", "-Command", "Get-TimeZone | Select-Object -Property DisplayName, StandardName | ConvertTo-Json"]).stdout)
        return data["DisplayName"]
    if kind == "desktop_background":
        wallpaper = registry(r"Control Panel\Desktop", "WallPaper")
        if wallpaper is None:
            raise BlockedRule("desktop_wallpaper_registry_unavailable", "environment")
        return "True" if wallpaper == "" else "False"
    if kind == "storage_sense_run_frequency":
        path = r"Software\Microsoft\Windows\CurrentVersion\StorageSense\Parameters\StoragePolicy"
        value = registry(path, "2048") if str(registry(path, "01")) == "1" else None
        return str(value) if value is not None else None
    if kind == "system_notifications":
        value = registry(r"Software\Microsoft\Windows\CurrentVersion\PushNotifications", "ToastEnabled")
        return "True" if str(value) == "0" else "False" if value is None or value == "" else None
    if kind == "night_light_state":
        path = r"Software\Microsoft\Windows\CurrentVersion\CloudStore\Store\DefaultAccount\Current\default$windows.data.bluelightreduction.settings\windows.data.bluelightreduction.settings"
        data = registry(path, "Data")
        if not isinstance(data, (bytes, bytearray)) or len(data) <= 24:
            raise BlockedRule("night_light_registry_schema_unavailable", "environment")
        if data[24] != 1:
            return False
        if data[28] == 202:
            return [True]
        start_minute = data[30] if data[29] else 0
        index = 33 if start_minute == 0 else 35
        end_minute = data[index + 2] if data[index + 1] else 0

        def formatted(hour, minute):
            suffix = "AM" if hour < 12 else "PM"
            return f"{hour if hour < 12 else hour - 12:02d}:{minute:02d} {suffix}"

        return [True, formatted(data[28], start_minute), formatted(data[index], end_minute)]
    raise BlockedRule("windows_getter_not_implemented:" + kind)
