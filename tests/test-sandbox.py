# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import ctypes
import os
import subprocess
import time
from ctypes import wintypes
from pathlib import Path

import win32api
from pywinauto import Desktop

EDGE_PATH = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
NEW_TAB_TITLE = r"(?i)^(new tab|\u65b0\u5efa\u6807\u7b7e\u9875|\u65b0\u6807\u7b7e\u9875)(\s*\(Ctrl\+T\))?$"


def process_path(pid: int) -> str:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    query = kernel32.QueryFullProcessImageNameW
    query.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    query.restype = wintypes.BOOL
    process = win32api.OpenProcess(0x1000, False, pid)
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not query(int(process), 0, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return os.path.normcase(buffer.value)
    finally:
        process.Close()


def main() -> None:
    if not EDGE_PATH.is_file():
        raise FileNotFoundError(EDGE_PATH)
    native = Desktop(backend="win32")
    previous_handles = {window.handle for window in native.windows(class_name="Chrome_WidgetWin_1", visible_only=True)}
    subprocess.Popen([str(EDGE_PATH), "--new-window", "about:blank"])
    print("Edge started. Waiting 20 seconds...", flush=True)
    time.sleep(20)

    candidates = [
        window
        for window in native.windows(class_name="Chrome_WidgetWin_1", visible_only=True)
        if window.handle not in previous_handles
        and process_path(window.element_info.process_id) == os.path.normcase(str(EDGE_PATH))
    ]
    if len(candidates) != 1:
        raise RuntimeError(f"Expected one new Edge window, found {len(candidates)}. No clicks performed.")
    native_window = candidates[0]
    target = Desktop(backend="uia").window(handle=native_window.handle)
    print(f"Target HWND=0x{native_window.handle:X}, native PID={native_window.element_info.process_id}", flush=True)

    for index in range(1, 11):
        time.sleep(10)
        native_window.set_focus()
        button = target.child_window(title_re=NEW_TAB_TITLE, control_type="Button")
        button.wait("exists visible enabled", timeout=5)
        button.click_input()
        print(f"Clicked New Tab {index}/10", flush=True)
    print("Done. The Edge window and its tabs are left open.", flush=True)


if __name__ == "__main__":
    main()
