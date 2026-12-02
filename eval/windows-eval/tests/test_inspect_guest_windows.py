# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import pytest
from inspect_guest_windows import collect_windows, main, summarize


def test_summary_distinguishes_title_match_uia_and_hidden_chrome_windows():
    windows = [
        {"hwnd": 1, "visible": True, "title_matches": True, "process": {"name": "chrome.exe"}},
        {"hwnd": 2, "visible": True, "title_matches": True, "process": {"name": "CHROME.EXE"}},
        {"hwnd": 3, "visible": False, "title_matches": False, "process": {"name": "chrome.exe"}},
        {"hwnd": 4, "visible": True, "title_matches": True, "process": {"name": "msedge.exe"}},
        {"hwnd": 5, "visible": False, "process": {"pid": 99, "error": {}}},
    ]
    result = summarize(windows, [{"hwnd": 1}, {"hwnd": 4}], [1, 4])
    assert result["win32_top_level_count"] == 5
    assert result["win32_visible_count"] == 3
    assert result["chrome_window_count"] == 3
    assert result["chrome_visible_count"] == 2
    assert result["chrome_visible_title_match_handles"] == [1, 2]
    assert result["chrome_visible_missing_from_uia"] == [2]
    assert result["uia_current_fsq_query_handles"] == [1, 4]


@pytest.mark.parametrize("operation", [lambda: collect_windows(".*Chrome"), main])
def test_guest_guard_prevents_host_window_access(monkeypatch, operation):
    def deny():
        raise RuntimeError("guest_only_operation")

    monkeypatch.setattr("inspect_guest_windows.require_guest", deny)
    with pytest.raises(RuntimeError, match="guest_only_operation"):
        operation()
