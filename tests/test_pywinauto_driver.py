# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import subprocess
import sys
import warnings
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageGrab

from fsq_agent.drivers.windows import _pywinauto
from fsq_agent.drivers.windows._pywinauto import PW_RENDERFULLCONTENT, PywinautoWindowsDriver
from fsq_agent.models import (
    ConfigurationError,
    SampleColorParams,
    WindowsClickOnParams,
    WindowsDoubleClickOnParams,
    WindowsDragToParams,
    WindowsHoverOnParams,
    WindowsLaunchAppParams,
    WindowsPressKeyParams,
    WindowsRightClickOnParams,
    WindowsScrollOnParams,
    WindowsTypeTextParams,
)


class _DynamicRect:
    def __init__(self, state: dict[str, bool]) -> None:
        self._state = state

    def mid_point(self) -> tuple[int, int]:
        if self._state["iconic"]:
            return (-32000, -32000)
        return (240, 180)


class _FakeControlWrapper:
    def __init__(self, events: list[str], state: dict[str, bool]) -> None:
        self._events = events
        self._state = state

    def click_input(self, **kwargs: object) -> None:
        button = kwargs.get("button", "left")
        self._events.append(f"click:{button}:iconic={self._state['iconic']}:focused={self._state['focused']}")

    def double_click_input(self, **kwargs: object) -> None:
        button = kwargs.get("button", "left")
        self._events.append(f"double_click:{button}:iconic={self._state['iconic']}:focused={self._state['focused']}")

    def set_focus(self) -> None:
        self._events.append(f"control_set_focus:iconic={self._state['iconic']}:focused={self._state['focused']}")

    def type_keys(self, text: str, **kwargs: object) -> None:
        assert kwargs["set_foreground"] is False
        self._events.append(f"type_keys:{text}:iconic={self._state['iconic']}:focused={self._state['focused']}")

    def rectangle(self) -> _DynamicRect:
        self._events.append(f"rect:iconic={self._state['iconic']}:focused={self._state['focused']}")
        return _DynamicRect(self._state)


class _FakeControlSpec:
    def __init__(self, wrapper: _FakeControlWrapper) -> None:
        self._wrapper = wrapper

    def exists(self) -> bool:
        return True

    def wrapper_object(self) -> _FakeControlWrapper:
        return self._wrapper


class _FakeInteractiveWindow:
    def __init__(self, handle: int, process_id: int, events: list[str], state: dict[str, bool]) -> None:
        self.handle = handle
        self.process_id = process_id
        self._events = events
        self._state = state
        self._wrapper = _FakeControlWrapper(events, state)

    def wait(self, wait_for: str, timeout: float | None = None) -> _FakeInteractiveWindow:
        return self

    def set_focus(self) -> None:
        self._state["focused"] = True
        self._events.append(f"set_focus:{self.handle}:iconic={self._state['iconic']}")

    def child_window(self, **kwargs: object) -> _FakeControlSpec:
        self._events.append(f"child_window:iconic={self._state['iconic']}:focused={self._state['focused']}")
        return _FakeControlSpec(self._wrapper)

    def type_keys(self, key: str, **kwargs: object) -> None:
        assert kwargs["set_foreground"] is False
        self._events.append(f"window_type_keys:{key}:iconic={self._state['iconic']}:focused={self._state['focused']}")


class _FakeMouse:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    def move(self, *, coords: tuple[int, int]) -> None:
        self._events.append(f"mouse_move:{coords}")

    def scroll(self, *, coords: tuple[int, int], wheel_dist: int) -> None:
        self._events.append(f"mouse_scroll:{coords}:{wheel_dist}")

    def press(self, *, coords: tuple[int, int], button: str) -> None:
        self._events.append(f"mouse_press:{coords}:{button}")

    def release(self, *, coords: tuple[int, int], button: str) -> None:
        self._events.append(f"mouse_release:{coords}:{button}")

    def click(self, *, coords: tuple[int, int], button: str = "left") -> None:
        self._events.append(f"mouse_click:{coords}:{button}")

    def double_click(self, *, coords: tuple[int, int], button: str = "left") -> None:
        self._events.append(f"mouse_double_click:{coords}:{button}")


def test_launch_app_restores_iconic_hwnd_and_sets_focus_after_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    state = {"iconic": True, "focused": False}
    hwnd = 4201
    pid = 9101
    exe_path = r"C:\Apps\Demo\demo.exe"
    window = _FakeInteractiveWindow(hwnd, pid, events, state)

    class _FakeApp:
        def __init__(self, backend: str = "uia") -> None:
            self.process = pid

        def start(self, cmd: str) -> _FakeApp:
            events.append("app_start")
            return self

        def connect(self, **kwargs: object) -> _FakeApp:
            return self

        def window(self, **kwargs: object) -> _FakeInteractiveWindow:
            return window

        def kill(self) -> None:
            events.append("app_kill")

    driver = PywinautoWindowsDriver(app_path=exe_path, window_title_re="Demo")
    monkeypatch.setattr(driver, "_application_cls", lambda: _FakeApp)
    monkeypatch.setattr(driver, "_snapshot_pre_launch_state", lambda _norm: (set(), set(), set(), set()))
    monkeypatch.setattr(driver, "_list_top_windows", lambda **kwargs: [window])
    monkeypatch.setattr(driver, "_process_executable_path", lambda _pid: exe_path)
    monkeypatch.setattr(driver, "_is_win32_window", lambda candidate: candidate == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda candidate: candidate == hwnd and state["iconic"])
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: hwnd if state["focused"] else 0)

    def _restore(candidate: int, *, activate: bool = True) -> None:
        assert candidate == hwnd
        assert activate is True
        state["iconic"] = False
        events.append(f"restore:{candidate}")

    monkeypatch.setattr(driver, "_restore_window", _restore)

    try:
        ctx_before = driver.context()
        assert ctx_before["metadata"]["app_launched"] is False
        result = driver.launch_app(WindowsLaunchAppParams())
        assert result["status"] == "passed"
        ctx_after = driver.context()
        assert ctx_after["metadata"]["app_launched"] is True
        assert events == [
            "app_start",
            f"restore:{hwnd}",
            f"set_focus:{hwnd}:iconic=False",
        ]
    finally:
        driver.close()


@pytest.mark.parametrize(
    ("action_label", "invoke", "expected_tail"),
    [
        (
            "click_on",
            lambda d: d.click_on(WindowsClickOnParams(target="Click Save", locator={"title": "Save"})),
            ["child_window:iconic=False:focused=True", "click:left:iconic=False:focused=True"],
        ),
        (
            "double_click_on",
            lambda d: d.double_click_on(WindowsDoubleClickOnParams(target="Open item", locator={"title": "Item"})),
            ["child_window:iconic=False:focused=True", "double_click:left:iconic=False:focused=True"],
        ),
        (
            "right_click_on",
            lambda d: d.right_click_on(WindowsRightClickOnParams(target="Context menu", locator={"title": "Item"})),
            ["child_window:iconic=False:focused=True", "click:right:iconic=False:focused=True"],
        ),
        (
            "type_text",
            lambda d: d.type_text(WindowsTypeTextParams(target="Search box", locator={"automation_id": "Search"}, text="fsq", clear=True)),
            [
                "child_window:iconic=False:focused=True",
                "click:left:iconic=False:focused=True",
                "control_set_focus:iconic=False:focused=True",
                "type_keys:^a{BACKSPACE}:iconic=False:focused=True",
                "type_keys:fsq:iconic=False:focused=True",
            ],
        ),
        (
            "press_key",
            lambda d: d.press_key(WindowsPressKeyParams(key="{ENTER}")),
            ["window_type_keys:{ENTER}:iconic=False:focused=True"],
        ),
        (
            "hover_on",
            lambda d: d.hover_on(WindowsHoverOnParams(target="Hover menu", locator={"title": "Menu"})),
            [
                "child_window:iconic=False:focused=True",
                "rect:iconic=False:focused=True",
                "mouse_move:(240, 180)",
            ],
        ),
        (
            "scroll_on",
            lambda d: d.scroll_on(WindowsScrollOnParams(target="Scroll list", locator={"automation_id": "List"}, wheel_dist=-3)),
            [
                "child_window:iconic=False:focused=True",
                "rect:iconic=False:focused=True",
                "mouse_scroll:(240, 180):-3",
            ],
        ),
        (
            "drag_to",
            lambda d: d.drag_to(
                WindowsDragToParams(
                    target="Drag item",
                    source={"locator": {"automation_id": "Card"}},
                    destination={"offset": {"x": 15, "y": 0}},
                )
            ),
            [
                "child_window:iconic=False:focused=True",
                "rect:iconic=False:focused=True",
                "mouse_press:(240, 180):left",
                "mouse_move:(255, 180)",
                "mouse_release:(255, 180):left",
            ],
        ),
    ],
)
@pytest.mark.parametrize("focus_locked", [False, True])
def test_all_eight_interactions_restore_minimized_window_and_focus_before_resolving_or_acting(
    monkeypatch: pytest.MonkeyPatch,
    action_label: str,
    invoke: Any,
    expected_tail: list[str],
    focus_locked: bool,
) -> None:
    events: list[str] = []
    state = {"iconic": True, "focused": False}
    hwnd = 5500
    window = _FakeInteractiveWindow(hwnd, 7700, events, state)
    mouse = _FakeMouse(events)

    driver = PywinautoWindowsDriver(window_title_re=".*Demo")
    driver._bound_handle = hwnd
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_mouse_module", lambda: mouse)
    monkeypatch.setattr(driver, "_is_win32_window", lambda candidate: candidate == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda candidate: candidate == hwnd and state["iconic"])
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: hwnd if state["focused"] else 0)

    def _blocked_focus() -> None:
        events.append("focus_locked")
        raise RuntimeError("SetForegroundWindow blocked by foreground lock")

    if focus_locked:
        monkeypatch.setattr(window, "set_focus", _blocked_focus)

    def _restore(candidate: int, *, activate: bool = True) -> None:
        assert candidate == hwnd
        assert activate is True
        state["iconic"] = False
        events.append(f"restore:{candidate}")

    monkeypatch.setattr(driver, "_restore_window", _restore)

    try:
        if focus_locked:
            with pytest.raises(RuntimeError, match="foreground lock"):
                invoke(driver)
            assert events == [f"restore:{hwnd}", "focus_locked"]
            return
        result = invoke(driver)
        assert result["status"] == "passed", f"{action_label} failed"
        assert events == [
            f"restore:{hwnd}",
            f"set_focus:{hwnd}:iconic=False",
            *expected_tail,
        ]
    finally:
        driver.close()


@pytest.mark.parametrize("focus_locked", [False, True])
def test_ensure_window_foreground_preserves_non_native_wrapper_behavior_without_swallowing_focus_errors(monkeypatch: pytest.MonkeyPatch, focus_locked: bool) -> None:
    calls: list[str] = []

    class _WrapperWindow:
        handle = 999

        def is_minimized(self) -> bool:
            return True

        def restore(self) -> None:
            calls.append("wrapper_restore")

        def set_focus(self) -> None:
            calls.append("wrapper_set_focus")
            if focus_locked:
                raise RuntimeError("SetForegroundWindow blocked by foreground lock")

    driver = PywinautoWindowsDriver(window_title_re=".*Wrapper")
    monkeypatch.setattr(driver, "_is_win32_window", lambda _hwnd: False)

    window = _WrapperWindow()
    try:
        if focus_locked:
            with pytest.raises(RuntimeError, match="foreground lock"):
                driver._ensure_window_foreground(window)
        else:
            assert driver._ensure_window_foreground(window) == (window, None)
        assert calls == ["wrapper_restore", "wrapper_set_focus"]
    finally:
        driver.close()


@pytest.mark.parametrize(
    ("owners", "foreground_pid", "allowed"),
    [
        ({7003: 7002, 7002: 7001}, 8800, True),
        ({7003: 0}, 8800, False),  # A same-PID sibling is not a popup of the bound HWND.
        ({7003: 7001}, 9900, False),  # Do not admit an owned window of another process.
        ({7003: 7002, 7002: 7003}, 8800, False),  # Inconsistent ownership cannot authorize input.
    ],
)
def test_press_key_requires_foreground_to_be_the_target_or_its_owned_popup_chain(monkeypatch: pytest.MonkeyPatch, owners: dict[int, int], foreground_pid: int, allowed: bool) -> None:
    hwnd, popup_hwnd = 7001, 7003
    events: list[str] = []
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: popup_hwnd)
    monkeypatch.setattr(driver, "_window_process_id", lambda handle: foreground_pid if handle == popup_hwnd else 8800)
    monkeypatch.setattr(driver, "_window_owner_handle", owners.__getitem__)

    try:
        if allowed:
            assert driver.press_key(WindowsPressKeyParams(key="{ENTER}"))["status"] == "passed"
            assert events == [f"set_focus:{hwnd}:iconic=False", "window_type_keys:{ENTER}:iconic=False:focused=True"]
        else:
            with pytest.raises(RuntimeError, match="foreground window"):
                driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
            assert events == [f"set_focus:{hwnd}:iconic=False"]
    finally:
        driver.close()


@pytest.mark.parametrize("focus_delay", [0.010, None], ids=["delayed-target", "permanent-same-pid-sibling"])
def test_press_key_waits_only_for_an_authorized_foreground_after_focus(monkeypatch: pytest.MonkeyPatch, focus_delay: float | None) -> None:
    hwnd, sibling = 7001, 7003
    events: list[str] = []
    now = 0.0
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    driver._bound_handle = hwnd
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: hwnd if focus_delay is not None and now >= focus_delay else sibling)
    monkeypatch.setattr(driver, "_window_process_id", lambda _handle: 8800)
    monkeypatch.setattr(driver, "_window_owner_handle", lambda _handle: 0)

    def _sleep(seconds: float) -> None:
        nonlocal now
        assert events == [f"set_focus:{hwnd}:iconic=False"]
        assert 0 < seconds <= 0.010
        now += seconds
        assert now <= 0.250

    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: now, sleep=_sleep))
    try:
        if focus_delay is None:
            with pytest.raises(RuntimeError, match="foreground window"):
                driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
            assert now == pytest.approx(0.250)
            assert events == [f"set_focus:{hwnd}:iconic=False"]
        else:
            assert driver.press_key(WindowsPressKeyParams(key="{ENTER}"))["status"] == "passed"
            assert now == pytest.approx(focus_delay)
            assert events == [f"set_focus:{hwnd}:iconic=False", "window_type_keys:{ENTER}:iconic=False:focused=True"]
    finally:
        driver.close()


@pytest.mark.parametrize("observation_end", [0.250, 0.251], ids=["at-deadline", "past-deadline"])
def test_press_key_rejects_successful_foreground_observation_completed_at_or_after_deadline(monkeypatch: pytest.MonkeyPatch, observation_end: float) -> None:
    hwnd = 7001
    events: list[str] = []
    now = 0.0
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    driver._bound_handle = hwnd
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_window_process_id", lambda _handle: None)

    def _foreground() -> int:
        nonlocal now
        if now == 0.0:
            return 0
        now = observation_end
        return hwnd

    def _sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        assert 0 < now < 0.250

    monkeypatch.setattr(driver, "_foreground_window_handle", _foreground)
    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: now, sleep=_sleep))
    try:
        with pytest.raises(RuntimeError, match="foreground window"):
            driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
        assert now == observation_end
        assert events == [f"set_focus:{hwnd}:iconic=False"]
    finally:
        driver.close()


@pytest.mark.parametrize(
    ("owner_error", "at_dispatch"),
    [(1400, False), (0, False), (5, False), (1400, True), (0, True)],
    ids=["invalid-hwnd", "invalid-hwnd-without-error", "other-winerror", "dispatch-invalid-hwnd", "dispatch-invalid-hwnd-without-error"],
)
def test_press_key_retries_disappearing_popup_only_during_foreground_wait(monkeypatch: pytest.MonkeyPatch, owner_error: int, at_dispatch: bool) -> None:
    hwnd, popup = 7001, 7002
    events: list[str] = []
    sleeps: list[float] = []
    native_error = OSError("GetWindow failed")
    native_error.winerror = owner_error
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    driver._bound_handle = hwnd
    observations = iter([hwnd, popup, hwnd] if at_dispatch else [popup, hwnd, hwnd])
    popup_pid_read = False
    popup_closed = False

    def _get_pid(handle: int) -> int:
        nonlocal popup_pid_read
        popup_pid_read |= handle == popup
        return 8800

    def _get_window(handle: int, command: int) -> int:
        nonlocal popup_closed
        assert popup_pid_read
        assert (handle, command) == (popup, 4)
        popup_closed = True
        return 0

    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd or (handle == popup and not popup_closed))
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: next(observations))
    monkeypatch.setattr(driver, "_window_process_id", _get_pid)
    monkeypatch.setattr(_pywinauto, "_get_window_api", lambda: _get_window)
    monkeypatch.setattr(ctypes, "set_last_error", lambda _error: None, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: owner_error, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda _error: native_error, raising=False)
    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))
    try:
        if at_dispatch or owner_error == 5:
            if owner_error:
                with pytest.raises(OSError, match="GetWindow failed") as exc_info:
                    driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
                assert exc_info.value is native_error
            else:
                with pytest.raises(RuntimeError, match="Window disappeared during Win32 popup ownership check"):
                    driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
            assert not sleeps
            assert events == [f"set_focus:{hwnd}:iconic=False"]
        else:
            assert driver.press_key(WindowsPressKeyParams(key="{ENTER}"))["status"] == "passed"
            assert sleeps == [0.010]
            assert events == [f"set_focus:{hwnd}:iconic=False", "window_type_keys:{ENTER}:iconic=False:focused=True"]
    finally:
        driver.close()


@pytest.mark.parametrize("popup_at_dispatch", [False, True], ids=["unowned-sibling", "unstable-owned-popup"])
def test_press_key_checks_foreground_again_at_dispatch_without_waiting(monkeypatch: pytest.MonkeyPatch, popup_at_dispatch: bool) -> None:
    hwnd, popup, sibling = 7001, 7002, 7003
    events: list[str] = []
    observations = iter([hwnd, popup, sibling] if popup_at_dispatch else [hwnd, sibling])
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    driver._bound_handle = hwnd
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: next(observations))
    monkeypatch.setattr(driver, "_window_process_id", lambda _handle: 8800)
    monkeypatch.setattr(driver, "_window_owner_handle", {popup: hwnd, sibling: 0}.__getitem__)
    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _seconds: pytest.fail("dispatch must not wait")))

    try:
        with pytest.raises(RuntimeError, match="foreground window"):
            driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
        assert events == [f"set_focus:{hwnd}:iconic=False"]
    finally:
        driver.close()


@pytest.mark.parametrize(
    ("phase", "focus_available", "process_name", "window_class", "expected_process", "expected_class"),
    [
        ("activation_wait", True, "msedge.exe", "Chrome_WidgetWin_1", "msedge.exe", "Chrome_WidgetWin_1"),
        ("pre_dispatch", True, "My 应用.exe", "#32770", "My%20%E5%BA%94%E7%94%A8.exe", "#32770"),
        ("pre_dispatch", True, "My\u00a0App.exe", "#32770", "My%C2%A0App.exe", "#32770"),
        ("pre_dispatch", False, "classified.exe", "App_classified", "None", "None"),
        ("pre_dispatch", True, "explorer.exe", "unsafe\nfg_pid=123", "explorer.exe", "None"),
    ],
)
def test_press_key_foreground_failure_reports_safe_diagnostics(
    monkeypatch: pytest.MonkeyPatch, phase: str, focus_available: bool, process_name: str, window_class: str, expected_process: str, expected_class: str
) -> None:
    hwnd, competing_hwnd, owner_hwnd = 7001, 7003, 7004
    target_pid, competing_pid = 8800, 9900
    events: list[str] = []
    window = _FakeInteractiveWindow(hwnd, target_pid, events, {"iconic": False, "focused": False})
    if not focus_available:
        monkeypatch.setattr(window, "set_focus", None)
    foreground = iter([hwnd, competing_hwnd] if phase == "pre_dispatch" else [])
    subsequent_hwnd = hwnd if phase == "pre_dispatch" else competing_hwnd
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    driver.configure_snapshot_redaction(("classified",))
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: next(foreground, subsequent_hwnd))
    monkeypatch.setattr(driver, "_window_process_id", {hwnd: target_pid, competing_hwnd: competing_pid}.__getitem__)
    monkeypatch.setattr(driver, "_process_executable_path", {competing_pid: f"C:\\Users\\private-profile\\{process_name}"}.__getitem__)
    monkeypatch.setattr(driver, "_window_class_name", {competing_hwnd: window_class}.__getitem__)
    monkeypatch.setattr(driver, "_window_owner_handle", {competing_hwnd: owner_hwnd}.__getitem__)
    sleeps: list[float] = []
    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))

    try:
        with pytest.raises(RuntimeError, match="foreground window") as exc_info:
            driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
        prefix = f"Could not verify the Windows target or an owned popup as the foreground window (hwnd={hwnd}). "
        message = str(exc_info.value)
        assert message.startswith(prefix)
        assert dict(field.split("=", 1) for field in message[len(prefix) :].split()) == {
            "phase": phase,
            "target_pid": str(target_pid),
            "target_iconic": "False",
            "fg_hwnd": str(competing_hwnd),
            "fg_source": "gate",
            "fg_pid": str(competing_pid),
            "fg_process": expected_process,
            "fg_class": expected_class,
            "fg_owner_hwnd": str(owner_hwnd),
            "set_focus_error": "not_raised" if focus_available else "not_called",
        }
        assert "private-profile" not in message
        assert "classified" not in message
        assert "\n" not in message
        assert sum(sleeps) == pytest.approx(0.250 if phase == "activation_wait" else 0.0)
        assert events == ([f"set_focus:{hwnd}:iconic=False"] if focus_available else [])
    finally:
        driver.close()


@pytest.mark.parametrize("foreground_snapshot", [7003, 0, None], ids=["metadata-errors", "no-foreground", "foreground-probe-error"])
def test_press_key_foreground_diagnostic_probe_errors_preserve_runtime_error(monkeypatch: pytest.MonkeyPatch, foreground_snapshot: int | None) -> None:
    hwnd, competing_hwnd = 7001, 7003
    events: list[str] = []
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    iconic = iter([False, False, True, True])  # The target minimizes after activation, before the dispatch check samples HWND.
    foreground = iter([hwnd, foreground_snapshot])

    def _fail_probe(*_args: object) -> None:
        raise OSError(r"probe failed at C:\Users\private-profile")

    def _foreground() -> int:
        handle = next(foreground)
        if handle is None:
            raise OSError(r"GetForegroundWindow failed at C:\Users\private-profile")
        return handle

    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: next(iconic))
    monkeypatch.setattr(driver, "_foreground_window_handle", _foreground)
    monkeypatch.setattr(driver, "_window_process_id", {hwnd: 8800, competing_hwnd: 9900}.__getitem__)
    monkeypatch.setattr(driver, "_process_executable_path", _fail_probe)
    monkeypatch.setattr(driver, "_window_owner_handle", _fail_probe)
    monkeypatch.setattr(driver, "_window_class_name", _fail_probe)

    try:
        with pytest.raises(RuntimeError, match="foreground window") as exc_info:
            driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
        message = str(exc_info.value)
        assert message.startswith(f"Could not verify the Windows target or an owned popup as the foreground window (hwnd={hwnd}). phase=pre_dispatch ")
        assert "target_pid=8800" in message
        assert f"fg_hwnd={foreground_snapshot}" in message
        assert "fg_source=diagnostic" in message
        assert f"fg_pid={9900 if foreground_snapshot else None}" in message
        assert "fg_process=None fg_class=None fg_owner_hwnd=None" in message
        assert "private-profile" not in message
        assert events == [f"set_focus:{hwnd}:iconic=False"]
    finally:
        driver.close()


@pytest.mark.parametrize(
    ("phase", "warning_action", "deny_profiler_removal"),
    [
        ("activation_wait", "always", False),
        ("activation_wait", "ignore", False),
        ("activation_wait", "error", False),
        ("pre_dispatch", "always", False),
        ("activation_wait", "always", True),
        ("activation_wait", "error", True),
    ],
)
def test_foreground_diagnostic_observes_uia_warning_without_changing_warning_policy(monkeypatch: pytest.MonkeyPatch, phase: str, warning_action: str, deny_profiler_removal: bool) -> None:
    def _set_focus() -> None:
        warnings.warn("The window has not been focused due to COMError: private-uia-error", RuntimeWarning, stacklevel=1)

    # Model the pinned UIA wrapper's direct warning without initializing COM on the test thread.
    monkeypatch.setattr(_set_focus, "__module__", "pywinauto.controls.uiawrapper")

    if deny_profiler_removal:

        def _setprofile(callback: Any) -> None:
            if callback is None:
                raise PermissionError("Runtime audit hook denied profiler removal")
            sys.setprofile(callback)

        monkeypatch.setattr(_pywinauto, "sys", SimpleNamespace(getprofile=sys.getprofile, setprofile=_setprofile))

    hwnd = 7001
    events: list[str] = []
    window = _FakeInteractiveWindow(hwnd, 8800, events, {"iconic": False, "focused": False})
    warning_target = window if phase == "activation_wait" else window._wrapper
    monkeypatch.setattr(warning_target, "set_focus", _set_focus)
    foreground = iter([hwnd, hwnd, hwnd] if phase == "pre_dispatch" else [])
    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_window_process_id", lambda _handle: None)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: next(foreground, 0))
    sleeps: list[float] = []
    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: sum(sleeps), sleep=sleeps.append))

    def _invoke_action() -> None:
        if phase == "activation_wait":
            driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
        else:
            driver.type_text(WindowsTypeTextParams(target="Search", locator={"title": "Search"}, text="input", clear=False))

    try:
        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter(warning_action, RuntimeWarning)
            if warning_action == "error":
                with pytest.raises(RuntimeWarning, match="The window has not been focused"):
                    driver.press_key(WindowsPressKeyParams(key="{ENTER}"))
                assert not sleeps
            else:
                with pytest.raises(RuntimeError, match="foreground window") as exc_info:
                    _invoke_action()
                message = str(exc_info.value)
                assert f"phase={phase}" in message
                assert "set_focus_error=warning" in message
                assert "private-uia-error" not in message
                if phase == "pre_dispatch":
                    assert not sleeps
                    assert events == [f"set_focus:{hwnd}:iconic=False", "child_window:iconic=False:focused=True", "click:left:iconic=False:focused=True"]
        assert [item.category for item in emitted] == ([RuntimeWarning] if warning_action == "always" else [])
    finally:
        driver.close()


def test_scroll_does_not_dispatch_after_focus_changes_during_control_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    hwnd = 7001
    events: list[str] = []
    state = {"iconic": False, "focused": False}
    window = _FakeInteractiveWindow(hwnd, 8800, events, state)
    original_child_window = window.child_window

    def _child_window(**kwargs: object) -> _FakeControlSpec:
        control = original_child_window(**kwargs)
        state["focused"] = False
        return control

    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(window, "child_window", _child_window)
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_mouse_module", lambda: _FakeMouse(events))
    monkeypatch.setattr(driver, "_is_win32_window", lambda handle: handle == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _handle: False)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: hwnd if state["focused"] else 7003)
    monkeypatch.setattr(driver, "_window_process_id", lambda _handle: 8800)
    monkeypatch.setattr(driver, "_window_owner_handle", lambda _handle: 0)

    try:
        with pytest.raises(RuntimeError, match="foreground window"):
            driver.scroll_on(WindowsScrollOnParams(target="List", locator={"title": "List"}, wheel_dist=1))
        assert events == [
            f"set_focus:{hwnd}:iconic=False",
            "child_window:iconic=False:focused=True",
            "rect:iconic=False:focused=False",
        ]
    finally:
        driver.close()


@pytest.mark.parametrize(
    ("fg_hwnd", "is_iconic"),
    [
        (7001, False),  # The target itself is foreground.
        (7002, False),  # An owned popup is foreground.
        (7003, False),  # An unrelated same-process sibling is foreground.
        (9100, False),  # An unrelated process is foreground.
        (9100, True),  # The target is minimized and must be restored without activation.
    ],
)
def test_screenshot_uses_only_bound_hwnd_even_if_foreground_changes_during_capture(monkeypatch: pytest.MonkeyPatch, fg_hwnd: int, is_iconic: bool) -> None:
    target_hwnd = 7001
    target_pid = 8800
    events: list[str] = []
    iconic_state = {"iconic": is_iconic}
    foreground = [fg_hwnd]

    class _BoundWindow:
        handle = target_hwnd
        process_id = target_pid

        def capture_as_image(self) -> Image.Image:
            pytest.fail("A bound Win32 window must never be captured with a desktop grab.")

    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: _BoundWindow())
    monkeypatch.setattr(driver, "_is_win32_window", lambda hwnd: hwnd == target_hwnd)
    monkeypatch.setattr(ImageGrab, "grab", lambda **kwargs: pytest.fail("The driver must not grab desktop pixels."))
    monkeypatch.setattr(driver, "_is_window_iconic", lambda hwnd: hwnd == target_hwnd and iconic_state["iconic"])

    def _restore_no_activate(hwnd: int, *, activate: bool = True) -> None:
        assert foreground[0] == fg_hwnd
        events.append(f"restore:{hwnd}:activate={activate}")
        iconic_state["iconic"] = False

    def _reminimize_no_activate(hwnd: int) -> None:
        assert foreground[0] == 9999
        events.append(f"minimize_no_activate:{hwnd}")
        iconic_state["iconic"] = True

    monkeypatch.setattr(driver, "_restore_window", _restore_no_activate)
    monkeypatch.setattr(driver, "_minimize_window_no_activate", _reminimize_no_activate)
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: foreground[0])
    monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: target_pid if hwnd in (7001, 7002, 7003) else 4444)

    def _fake_print_window(hwnd: int) -> Image.Image:
        assert hwnd == target_hwnd
        assert iconic_state["iconic"] is False
        foreground[0] = 9999
        events.append(f"print_window:{hwnd}")
        return Image.new("RGB", (80, 60), (220, 40, 30))

    monkeypatch.setattr(driver, "_capture_window_via_print_window", _fake_print_window)

    try:
        png_bytes = driver.screenshot()
        assert foreground == [9999]
        if is_iconic:
            assert events == [
                f"restore:{target_hwnd}:activate=False",
                f"print_window:{target_hwnd}",
                f"minimize_no_activate:{target_hwnd}",
            ]
            assert iconic_state["iconic"] is True
        else:
            assert events == [f"print_window:{target_hwnd}"]
        decoded = Image.open(BytesIO(png_bytes))
        assert decoded.format == "PNG"
        assert decoded.size == (80, 60)
        assert decoded.getpixel((5, 5)) == (220, 40, 30)
    finally:
        driver.close()


@pytest.mark.parametrize("is_iconic", [False, True])
def test_screenshot_raises_when_print_window_fails_without_a_desktop_fallback(
    monkeypatch: pytest.MonkeyPatch,
    is_iconic: bool,
) -> None:
    target_hwnd = 7001
    iconic = is_iconic

    class _BoundWindow:
        handle = target_hwnd
        process_id = 8800

        def capture_as_image(self) -> Image.Image:
            pytest.fail("The driver must not grab desktop pixels on PrintWindow failure.")

    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: _BoundWindow())
    monkeypatch.setattr(driver, "_is_win32_window", lambda hwnd: hwnd == target_hwnd)
    monkeypatch.setattr(ImageGrab, "grab", lambda **kwargs: pytest.fail("The driver must not grab desktop pixels on PrintWindow failure."))
    monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: 8800)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _hwnd: iconic)

    def _restore(hwnd: int, *, activate: bool) -> None:
        nonlocal iconic
        assert hwnd == target_hwnd
        assert not activate
        iconic = False

    def _minimize(hwnd: int) -> None:
        nonlocal iconic
        assert hwnd == target_hwnd
        iconic = True

    def _fail_capture(hwnd: int) -> Image.Image:
        assert hwnd == target_hwnd
        assert not iconic
        raise RuntimeError(f"Win32 PrintWindow(PW_RENDERFULLCONTENT) failed for the bound window (hwnd={hwnd}).")

    monkeypatch.setattr(driver, "_restore_window", _restore)
    monkeypatch.setattr(driver, "_minimize_window_no_activate", _minimize)
    monkeypatch.setattr(driver, "_capture_window_via_print_window", _fail_capture)

    try:
        with pytest.raises(RuntimeError, match=r"PrintWindow\(PW_RENDERFULLCONTENT\) failed"):
            driver.screenshot()
        assert iconic == is_iconic
    finally:
        driver.close()


def test_screenshot_rejects_render_if_bound_handle_changes_ownership_during_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BoundWindow:
        handle = 7001

    owner_pid = 8800

    def _capture(hwnd: int) -> Image.Image:
        nonlocal owner_pid
        assert hwnd == _BoundWindow.handle
        owner_pid = 8801
        return Image.new("RGB", (16, 16), (1, 2, 3))

    driver = PywinautoWindowsDriver(window_title_re=".*Target")
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: _BoundWindow())
    monkeypatch.setattr(driver, "_is_win32_window", lambda hwnd: hwnd == _BoundWindow.handle)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda _hwnd: False)
    monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: owner_pid)
    monkeypatch.setattr(driver, "_capture_window_via_print_window", _capture)
    try:
        with pytest.raises(RuntimeError, match="target disappeared or changed ownership"):
            driver.screenshot()
    finally:
        driver.close()


def test_screenshot_non_win32_fake_handle_preserves_wrapper_capture_and_missing_image_error() -> None:
    class _FakeHandleWindow:
        handle = 101  # Not a real Win32 HWND

        def __init__(self, image: Image.Image | None) -> None:
            self._image = image

        def capture_as_image(self) -> Image.Image | None:
            return self._image

    driver = PywinautoWindowsDriver(window_title_re=".*Fake")
    driver._resolve_main_window = lambda **kwargs: _FakeHandleWindow(Image.new("RGB", (16, 16), (1, 2, 3)))  # type: ignore[method-assign]
    try:
        png = driver.screenshot()
        assert Image.open(BytesIO(png)).size == (16, 16)

        driver._resolve_main_window = lambda **kwargs: _FakeHandleWindow(None)  # type: ignore[method-assign]
        with pytest.raises(ConfigurationError, match="Windows screenshot capture returned no image"):
            driver.screenshot()
    finally:
        driver.close()


@pytest.mark.skipif(os.name != "nt", reason="Live Win32 GDI PrintWindow smoke test requires Windows")
def test_live_win32_print_window_captures_background_hwnd_without_gdi_handle_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes
    import threading
    from ctypes import wintypes

    assert PW_RENDERFULLCONTENT == 0x00000002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    create_window_ex = user32.CreateWindowExW
    create_window_ex.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    create_window_ex.restype = wintypes.HWND

    destroy_window = user32.DestroyWindow
    destroy_window.argtypes = [wintypes.HWND]
    destroy_window.restype = wintypes.BOOL

    show_window = user32.ShowWindow
    show_window.argtypes = [wintypes.HWND, ctypes.c_int]
    show_window.restype = wintypes.BOOL

    update_window = user32.UpdateWindow
    update_window.argtypes = [wintypes.HWND]
    update_window.restype = wintypes.BOOL

    peek_message = user32.PeekMessageW
    peek_message.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    peek_message.restype = wintypes.BOOL

    translate_message = user32.TranslateMessage
    translate_message.argtypes = [ctypes.POINTER(wintypes.MSG)]
    translate_message.restype = wintypes.BOOL

    dispatch_message = user32.DispatchMessageW
    dispatch_message.argtypes = [ctypes.POINTER(wintypes.MSG)]
    dispatch_message.restype = ctypes.c_ssize_t

    get_current_process = kernel32.GetCurrentProcess
    get_current_process.argtypes = []
    get_current_process.restype = wintypes.HANDLE

    get_gui_resources = user32.GetGuiResources
    get_gui_resources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    get_gui_resources.restype = wintypes.DWORD

    get_module_handle = kernel32.GetModuleHandleW
    get_module_handle.argtypes = [wintypes.LPCWSTR]
    get_module_handle.restype = wintypes.HMODULE

    ws_popup = 0x80000000
    ws_ex_toolwindow = 0x00000080
    ws_ex_noactivate = 0x08000000
    sw_shownoactivate = 4
    pm_remove = 0x0001
    gr_gdiobjects = 0

    ready = threading.Event()
    stop = threading.Event()
    created_hwnd: dict[str, int] = {}

    def _ui_window_thread() -> None:
        hinstance = get_module_handle(None)
        hwnd_val = create_window_ex(
            ws_ex_toolwindow | ws_ex_noactivate,
            "STATIC",
            "FSQPrintWindowSmoke",
            ws_popup,
            50,
            50,
            140,
            90,
            None,
            None,
            hinstance,
            None,
        )
        if hwnd_val:
            show_window(hwnd_val, sw_shownoactivate)
            update_window(hwnd_val)
            created_hwnd["hwnd"] = int(hwnd_val)
        ready.set()
        if not hwnd_val:
            return
        msg = wintypes.MSG()
        while not stop.is_set():
            while peek_message(ctypes.byref(msg), None, 0, 0, pm_remove):
                translate_message(ctypes.byref(msg))
                dispatch_message(ctypes.byref(msg))
            stop.wait(0.005)
        destroy_window(hwnd_val)

    ui_thread = threading.Thread(target=_ui_window_thread, daemon=True)
    ui_thread.start()
    assert ready.wait(5.0), "Timed out creating Win32 smoke test window"
    hwnd = created_hwnd.get("hwnd", 0)
    assert hwnd > 0, "CreateWindowExW failed to create test STATIC window"

    driver = PywinautoWindowsDriver(window_title_re="FSQPrintWindowSmoke")
    proc_handle = get_current_process()
    try:
        assert driver._is_win32_window(hwnd) is True

        # Warm up PIL imports before measuring steady-state GDI handle count across repeated captures.
        first_img = driver._capture_window_via_print_window(hwnd)
        assert first_img.mode == "RGB"
        assert first_img.size == (140, 90)

        gdi_before = int(get_gui_resources(proc_handle, gr_gdiobjects))
        for _ in range(5):
            captured = driver._capture_window_via_print_window(hwnd)
            assert captured.size == (140, 90)
        gdi_after = int(get_gui_resources(proc_handle, gr_gdiobjects))
        assert gdi_after <= gdi_before, f"GDI handle leak detected: before={gdi_before}, after={gdi_after}"

        # Also exercise full driver.screenshot() routing through PrintWindow on the worker executor.
        class _LiveBoundWindow:
            handle = hwnd

            def capture_as_image(self) -> Image.Image:
                raise AssertionError("Expected occluded path to use Win32 PrintWindow")

        monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: _LiveBoundWindow())
        png_bytes = driver.screenshot()
        decoded = Image.open(BytesIO(png_bytes))
        assert decoded.format == "PNG"
        assert decoded.size == (140, 90)
    finally:
        driver.close()
        stop.set()
        ui_thread.join(timeout=5.0)


@pytest.mark.skipif(os.name != "nt", reason="Live UIA minimized window resolution test requires Windows")
def test_live_uia_minimized_window_resolves_for_lossless_screenshot_and_restores_before_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import sys
    import threading
    import uuid
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    wndproc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    def_window_proc = user32.DefWindowProcW
    def_window_proc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    def_window_proc.restype = ctypes.c_ssize_t

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", wndproc_type),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    register_class = user32.RegisterClassW
    register_class.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    register_class.restype = wintypes.ATOM

    unregister_class = user32.UnregisterClassW
    unregister_class.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    unregister_class.restype = wintypes.BOOL

    create_window_ex = user32.CreateWindowExW
    create_window_ex.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    create_window_ex.restype = wintypes.HWND

    destroy_window = user32.DestroyWindow
    destroy_window.argtypes = [wintypes.HWND]
    destroy_window.restype = wintypes.BOOL

    show_window = user32.ShowWindow
    show_window.argtypes = [wintypes.HWND, ctypes.c_int]
    show_window.restype = wintypes.BOOL

    update_window = user32.UpdateWindow
    update_window.argtypes = [wintypes.HWND]
    update_window.restype = wintypes.BOOL

    peek_message = user32.PeekMessageW
    peek_message.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    peek_message.restype = wintypes.BOOL

    translate_message = user32.TranslateMessage
    translate_message.argtypes = [ctypes.POINTER(wintypes.MSG)]
    translate_message.restype = wintypes.BOOL

    dispatch_message = user32.DispatchMessageW
    dispatch_message.argtypes = [ctypes.POINTER(wintypes.MSG)]
    dispatch_message.restype = ctypes.c_ssize_t

    create_solid_brush = gdi32.CreateSolidBrush
    create_solid_brush.argtypes = [wintypes.COLORREF]
    create_solid_brush.restype = wintypes.HBRUSH

    delete_object = gdi32.DeleteObject
    delete_object.argtypes = [wintypes.HGDIOBJ]
    delete_object.restype = wintypes.BOOL

    get_module_handle = kernel32.GetModuleHandleW
    get_module_handle.argtypes = [wintypes.LPCWSTR]
    get_module_handle.restype = wintypes.HMODULE

    @wndproc_type
    def _wnd_proc(hwnd_arg: int, msg_arg: int, wparam_arg: int, lparam_arg: int) -> int:
        return int(def_window_proc(hwnd_arg, msg_arg, wparam_arg, lparam_arg))

    unique = uuid.uuid4().hex[:8]
    class_name = f"FSQUiaMinClass_{unique}"
    window_title = f"FSQUiaMinWindow_{unique}"
    ws_overlappedwindow = 0x00CF0000
    sw_shownoactivate = 4
    sw_minimize = 6
    pm_remove = 0x0001

    ready = threading.Event()
    stop = threading.Event()
    created: dict[str, int] = {}

    def _ui_thread_main() -> None:
        hinst = get_module_handle(None)
        brush = create_solid_brush(0x0022AA44)  # BGR -> RGB(68, 170, 34)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = _wnd_proc
        wc.hInstance = hinst
        wc.hbrBackground = brush
        wc.lpszClassName = class_name
        register_class(ctypes.byref(wc))
        hwnd_val = create_window_ex(
            0,
            class_name,
            window_title,
            ws_overlappedwindow,
            120,
            120,
            260,
            180,
            None,
            None,
            hinst,
            None,
        )
        if hwnd_val:
            show_window(hwnd_val, sw_shownoactivate)
            update_window(hwnd_val)
            show_window(hwnd_val, sw_minimize)
            created["hwnd"] = int(hwnd_val)
        ready.set()
        if hwnd_val:
            msg = wintypes.MSG()
            while not stop.is_set():
                while peek_message(ctypes.byref(msg), None, 0, 0, pm_remove):
                    translate_message(ctypes.byref(msg))
                    dispatch_message(ctypes.byref(msg))
                stop.wait(0.005)
            destroy_window(hwnd_val)
        unregister_class(class_name, hinst)
        if brush:
            delete_object(brush)

    ui_thread = threading.Thread(target=_ui_thread_main, daemon=True)
    ui_thread.start()
    assert ready.wait(5.0), "Timed out creating minimized UIA test window"
    hwnd = created.get("hwnd", 0)
    assert hwnd > 0

    # Exercise BOTH real UIA resolution paths without monkeypatching _resolve_main_window:
    # 1. window_title_re-only driver: screenshot() resolves minimized UIA window, captures full client surface via PrintWindow,
    #    and leaves the window minimized (lossless observation).
    title_driver = PywinautoWindowsDriver(window_title_re=f"^{window_title}$", backend_kind="uia")
    # 2. app_path-launched driver: _select_target_window resolves minimized UIA window via PID/exe match and press_key restores it.
    app_driver = PywinautoWindowsDriver(app_path=sys.executable, window_title_re=f"^{window_title}$", backend_kind="uia")
    app_driver._launched = True
    app_driver._launched_pid = os.getpid()
    app_driver._owns_process = False
    app_driver._pre_existing_handles = set()
    app_driver._pre_existing_pids = {os.getpid()}

    try:
        assert title_driver._is_window_iconic(hwnd) is True

        png_bytes = title_driver.screenshot()
        decoded = Image.open(BytesIO(png_bytes))
        assert decoded.format == "PNG"
        assert decoded.width >= 200
        assert decoded.height >= 120
        # Window MUST remain minimized after read-only screenshot observation.
        assert title_driver._is_window_iconic(hwnd) is True

        # Keep live window resolution and restoration, but do not depend on whether Windows grants
        # this CI process the foreground or emit any host keyboard input.
        from pywinauto.base_wrapper import BaseWrapper
        from pywinauto.controls.uiawrapper import UIAWrapper

        foreground = 0

        def _set_focus(wrapper: UIAWrapper) -> None:
            nonlocal foreground
            assert wrapper.handle == hwnd
            assert not app_driver._is_window_iconic(hwnd)
            foreground = hwnd

        monkeypatch.setattr(UIAWrapper, "set_focus", _set_focus)
        monkeypatch.setattr(app_driver, "_foreground_window_handle", lambda: foreground)
        monkeypatch.setattr(BaseWrapper, "type_keys", lambda self, *a, **kw: self)
        press_res = app_driver.press_key(WindowsPressKeyParams(key="{VK_SHIFT}"))
        assert press_res["status"] == "passed"
        assert app_driver._bound_handle == hwnd
        # Interaction action MUST have restored the minimized window!
        assert app_driver._is_window_iconic(hwnd) is False
    finally:
        title_driver.close()
        app_driver.close()
        stop.set()
        ui_thread.join(timeout=5.0)


def test_pywinauto_driver_point_actions_enforce_bound_window_bounds_and_foreground(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    state = {"iconic": True, "focused": False}
    hwnd = 6100
    window = _FakeInteractiveWindow(hwnd, 8800, events, state)
    mouse = _FakeMouse(events)
    driver = PywinautoWindowsDriver(window_title_re=".*CanvasApp")
    driver._bound_handle = hwnd
    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_mouse_module", lambda: mouse)
    monkeypatch.setattr(driver, "_is_win32_window", lambda candidate: candidate == hwnd)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda candidate: candidate == hwnd and state["iconic"])
    monkeypatch.setattr(driver, "_foreground_window_handle", lambda: hwnd if state["focused"] else 0)
    monkeypatch.setattr(driver, "_win32_window_rect", lambda candidate: (100, 200, 500, 600) if candidate == hwnd else None)

    def _restore(candidate: int, *, activate: bool = True) -> None:
        assert candidate == hwnd
        assert activate is True
        state["iconic"] = False
        events.append(f"restore:{candidate}")

    monkeypatch.setattr(driver, "_restore_window", _restore)
    try:
        assert driver.click_on(WindowsClickOnParams(point={"x": 250, "y": 350}))["status"] == "passed"
        assert driver.double_click_on(WindowsDoubleClickOnParams(point={"x": 260, "y": 360}))["status"] == "passed"
        assert driver.right_click_on(WindowsRightClickOnParams(point={"x": 270, "y": 370}))["status"] == "passed"
        assert driver.hover_on(WindowsHoverOnParams(point={"x": 280, "y": 380}))["status"] == "passed"
        assert driver.scroll_on(WindowsScrollOnParams(point={"x": 290, "y": 390}, wheel_dist=-2))["status"] == "passed"
        assert events == [
            f"restore:{hwnd}",
            f"set_focus:{hwnd}:iconic=False",
            "mouse_click:(250, 350):left",
            f"set_focus:{hwnd}:iconic=False",
            "mouse_double_click:(260, 360):left",
            f"set_focus:{hwnd}:iconic=False",
            "mouse_click:(270, 370):right",
            f"set_focus:{hwnd}:iconic=False",
            "mouse_move:(280, 380)",
            f"set_focus:{hwnd}:iconic=False",
            "mouse_scroll:(290, 390):-2",
        ]

        # Out-of-bounds screen point raises LookupError without dispatching host mouse input.
        events.clear()
        with pytest.raises(LookupError, match="outside the bound window bounds"):
            driver.click_on(WindowsClickOnParams(point={"x": 500, "y": 350}))
        assert events == [f"set_focus:{hwnd}:iconic=False"]
    finally:
        driver.close()


def test_pywinauto_driver_sample_color_supports_image_and_verified_pointer_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    hwnd = 6200
    state = {"iconic": False, "focused": True}
    events: list[str] = []
    window = _FakeInteractiveWindow(hwnd, 8900, events, state)
    driver = PywinautoWindowsDriver(window_title_re=".*ColorApp")
    driver._bound_handle = hwnd

    img = Image.new("RGB", (60, 40), (18, 52, 86))
    for px in range(20, 30):
        for py in range(10, 20):
            img.putpixel((px, py), (220, 60, 40))

    monkeypatch.setattr(driver, "_resolve_main_window", lambda **kwargs: window)
    monkeypatch.setattr(driver, "_is_win32_window", lambda candidate: candidate == hwnd)
    monkeypatch.setattr(driver, "_window_process_id", lambda candidate: 8900 if candidate == hwnd else None)
    monkeypatch.setattr(driver, "_is_window_iconic", lambda candidate: state["iconic"])
    monkeypatch.setattr(driver, "_win32_window_rect", lambda candidate: (100, 200, 160, 240))
    monkeypatch.setattr(driver, "_primary_screen_size", lambda _w=None: (1920, 1080))
    monkeypatch.setattr(driver, "_capture_window_via_print_window", lambda candidate: img.copy())

    try:
        ptr_res = driver.sample_color(SampleColorParams.model_validate({"region": {"left": 120, "top": 210, "right": 130, "bottom": 220}, "coordinate_space": "pointer"}))
        assert ptr_res["status"] == "passed"
        assert ptr_res["output"]["rgb"] == (220, 60, 40)
        assert ptr_res["output"]["hex"] == "#DC3C28"
        assert ptr_res["output"]["uniform"] is True
        assert ptr_res["output"]["image_bounds"] == {"x": 20, "y": 10, "width": 10, "height": 10}
        assert ptr_res["output"]["pointer_bounds"] == {"x": 120, "top": 210} or ptr_res["output"]["pointer_bounds"] == {
            "x": 120,
            "y": 210,
            "width": 10,
            "height": 10,
        }

        # Minimized window: image-space sampleColor succeeds, pointer-space sampleColor fails closed with pointer_mapping_unavailable.
        state["iconic"] = True
        monkeypatch.setattr(driver, "_restore_window", lambda candidate, *, activate=True: state.__setitem__("iconic", False))
        monkeypatch.setattr(driver, "_minimize_window_no_activate", lambda candidate: state.__setitem__("iconic", True))

        img_res = driver.sample_color(SampleColorParams.model_validate({"point": {"x": 25, "y": 15}, "coordinate_space": "image"}))
        assert img_res["status"] == "passed"
        assert img_res["output"]["hex"] == "#DC3C28"
        assert img_res["output"]["pointer_point"] is None
        assert state["iconic"] is True

        minimized_ptr_res = driver.sample_color(SampleColorParams.model_validate({"point": {"x": 125, "y": 215}, "coordinate_space": "pointer"}))
        assert minimized_ptr_res["status"] == "failed"
        assert minimized_ptr_res["failure_category"] == "observation_error"
        assert minimized_ptr_res["metadata"]["reason"] == "pointer_mapping_unavailable"
    finally:
        driver.close()


def _make_uwp_fake_desktop() -> Any:
    import re

    class _FakeWindow:
        def __init__(self, desktop: Any, handle: int, process_id: int, title: str, *, visible: bool = True) -> None:
            self._desktop = desktop
            self.handle = handle
            self.process_id = process_id
            self.title = title
            self.visible = visible
            self.closed = False

        def wait(self, wait_for: str, timeout: int = 0) -> _FakeWindow:
            if self.closed or self.handle not in self._desktop.windows:
                raise LookupError("window closed")
            if "visible" in wait_for and not self.visible:
                raise LookupError("window not visible")
            return self

        def set_focus(self) -> None:
            self._desktop.events.append(("set_focus", self.handle, self.process_id))

        def type_keys(self, key: str, **_kwargs: object) -> None:
            self._desktop.events.append(("type_keys", self.handle, self.process_id, key))

        def close(self) -> None:
            self.closed = True
            self._desktop.windows.pop(self.handle, None)
            self._desktop.events.append(("close_window", self.handle, self.process_id))

    class _FakeDesktop:
        def __init__(self) -> None:
            self.processes: dict[int, dict[str, Any]] = {}
            self.windows: dict[int, _FakeWindow] = {}
            self.events: list[tuple[Any, ...]] = []
            self.on_start: Any = None

        def add_process(self, exe_path: str, *, pid: int, alive: bool = True) -> int:
            self.processes[pid] = {"exe": exe_path, "alive": alive}
            return pid

        def add_window(self, pid: int, title: str, *, handle: int, visible: bool = True) -> _FakeWindow:
            win = _FakeWindow(self, handle, pid, title, visible=visible)
            self.windows[handle] = win
            return win

        def process_executable(self, pid: int) -> str | None:
            info = self.processes.get(pid)
            return None if info is None else str(info["exe"])

        def alive_pids(self) -> list[int]:
            return [pid for pid, info in self.processes.items() if info["alive"]]

        def find_top_windows(self, **kwargs: Any) -> list[_FakeWindow]:
            title_re = kwargs.get("title_re")
            handle = kwargs.get("handle")
            visible_only = kwargs.get("visible_only", True)
            matches: list[_FakeWindow] = []
            for win in list(self.windows.values()):
                if handle is not None and win.handle != handle:
                    continue
                if visible_only and not win.visible:
                    continue
                if title_re is not None and re.search(str(title_re), win.title) is None:
                    continue
                matches.append(win)
            return matches

        def make_app_cls(self) -> type[Any]:
            desktop = self

            class _FakeApp:
                def __init__(self, backend: str = "uia") -> None:
                    self.backend = backend
                    self.process: int | None = None

                def start(self, cmd: str) -> _FakeApp:
                    desktop.events.append(("start", cmd))
                    assert desktop.on_start is not None
                    self.process = desktop.on_start(desktop, cmd)
                    return self

                def connect(self, **kwargs: Any) -> _FakeApp:
                    if "process" in kwargs:
                        self.process = int(kwargs["process"])
                        return self
                    if "handle" in kwargs:
                        win = desktop.windows.get(int(kwargs["handle"]))
                        if win is None:
                            raise LookupError("handle not found")
                        self.process = win.process_id
                        return self
                    raise RuntimeError(f"unsupported connect kwargs: {kwargs}")

                def window(self, **kwargs: Any) -> _FakeWindow:
                    win = desktop.windows.get(int(kwargs["handle"]))
                    if win is None:
                        raise LookupError("window not found")
                    return win

                def kill(self) -> bool:
                    if self.process is not None and self.process in desktop.processes:
                        desktop.processes[self.process]["alive"] = False
                    desktop.events.append(("kill_process", self.process))
                    return True

            return _FakeApp

    return _FakeDesktop()


def test_pywinauto_driver_binds_uwp_host_frame_by_title_not_core_window_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = _make_uwp_fake_desktop()
    calc_exe = r"C:\Windows\System32\calc.exe"
    calc_app_exe = r"C:\Program Files\WindowsApps\Microsoft.WindowsCalculator\CalculatorApp.exe"
    settings_exe = r"C:\Windows\ImmersiveControlPanel\SystemSettings.exe"
    frame_host_exe = r"C:\Windows\System32\ApplicationFrameHost.exe"

    host_pid = desktop.add_process(frame_host_exe, pid=500)
    settings_pid = desktop.add_process(settings_exe, pid=510)
    settings_win = desktop.add_window(host_pid, "Settings", handle=901)
    core_window_pids: dict[int, list[int]] = {901: [settings_pid]}

    def on_start(d: Any, _cmd: str) -> int:
        stub_pid = d.add_process(calc_exe, pid=501, alive=False)
        calc_app_pid = d.add_process(calc_app_exe, pid=502, alive=True)
        d.add_window(host_pid, "计算器", handle=902)
        core_window_pids[902] = [calc_app_pid]
        return stub_pid

    desktop.on_start = on_start
    driver = PywinautoWindowsDriver(app_path=calc_exe, window_title_re="计算器")
    monkeypatch.setattr(driver, "_application_cls", desktop.make_app_cls)
    monkeypatch.setattr(driver, "_list_top_windows", desktop.find_top_windows)
    monkeypatch.setattr(driver, "_list_process_ids", desktop.alive_pids)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)
    monkeypatch.setattr(driver, "_window_specification_cls", lambda: lambda criteria: desktop.windows[criteria["handle"]])
    monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: desktop.windows[hwnd].process_id)

    try:
        assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
        assert driver._bound_handle == 902
        assert driver._owns_process is False
        driver.press_key(WindowsPressKeyParams(key="1"))
        assert [e for e in desktop.events if e[0] == "type_keys"] == [("type_keys", 902, 500, "1")]
    finally:
        driver.close()

    assert desktop.processes[host_pid]["alive"] is True
    assert settings_win.closed is False
    assert 902 in desktop.windows  # Generic hosting does not authenticate the target.


@pytest.fixture
def pid_free_session(monkeypatch: pytest.MonkeyPatch):
    """All desktop, process, clock and activation operations stay in memory."""
    desktop = _make_uwp_fake_desktop()
    exe = r"C:\Apps\Demo\demo.exe"
    desktop.add_process(r"C:\Windows\explorer.exe", pid=100)
    driver = PywinautoWindowsDriver(app_path=exe, window_title_re="Demo")
    now = [100.0]
    monkeypatch.setattr(_pywinauto, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    monkeypatch.setattr(_pywinauto, "WINDOW_READY_TIMEOUT_SECONDS", 3.0)
    monkeypatch.setattr(driver, "_application_cls", desktop.make_app_cls)
    monkeypatch.setattr(driver, "_list_top_windows", desktop.find_top_windows)
    monkeypatch.setattr(driver, "_list_process_ids", desktop.alive_pids)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)
    monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: desktop.windows[hwnd].process_id if hwnd in desktop.windows else None)
    monkeypatch.setattr(driver, "_window_handle_exists", lambda hwnd: hwnd in desktop.windows)
    monkeypatch.setattr(driver, "_window_specification_cls", lambda: lambda criteria: desktop.windows[criteria["handle"]])
    monkeypatch.setattr(driver, "_is_win32_window", lambda _hwnd: False)
    monkeypatch.setattr(driver, "_process_creation_time", lambda pid: desktop.processes[pid].get("created", 1e20) if desktop.processes[pid]["alive"] else None)

    def terminate(pid, _path, created):
        current = driver._process_creation_time(pid)
        if current is None:
            raise PermissionError("creation identity unavailable")
        if current != created:
            return
        app = desktop.make_app_cls()().connect(process=pid)
        app.kill()

    monkeypatch.setattr(driver, "_terminate_process_identity", terminate)
    try:
        yield desktop, driver, now, exe
    finally:
        driver.close()


@pytest.mark.parametrize("surface", ["driver", "harness", "tool"])
@pytest.mark.parametrize("with_args", [False, True])
def test_launch_output_keeps_base_argv_private_through_real_runner_and_tool(pid_free_session, monkeypatch, tmp_path, surface, with_args) -> None:
    from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter
    from fsq_agent.agent_engine import ToolCall
    from fsq_agent.core import ArtifactStore, EvidenceRecorder
    from fsq_agent.harnesses._windows import WindowsHarness
    from fsq_agent.models import ExecutableStep

    desktop, driver, _now, exe = pid_free_session
    base = ["--new-window", "--profile=private-base-fixture", "", "private path\\", '"private-quoted-fixture"', "private-duplicate-fixture", "private-duplicate-fixture"] if with_args else []
    extra = ["--step-extra", ""] if with_args else []
    driver.launch_args = list(base)

    def start(d, _cmd):
        d.add_window(200, "Demo", handle=701)
        return d.add_process(exe, pid=200)

    desktop.on_start = start
    # Fake SDK/OS observations only: launch_app, Harness dispatch, Runner, tool
    # formatting and durable EvidenceRecorder remain the production methods.
    png = BytesIO()
    Image.new("RGB", (4, 4), "teal").save(png, format="PNG")
    monkeypatch.setattr(driver, "screenshot", png.getvalue)
    harness = WindowsHarness(driver=driver, artifact_store=ArtifactStore(run_dir=tmp_path))
    step = ExecutableStep(step_id="launch", kind="action", action_name="launchApp", params={"extra_args": extra})
    projections = []
    if surface == "driver":
        result = driver.launch_app(WindowsLaunchAppParams(extra_args=extra))
        assert result["status"] == "passed"
        output = result["output"]
        projections.append(json.dumps(result))
    elif surface == "harness":
        result = harness.invoke_action(step, harness.get_context())
        assert result.status == "passed"
        output = result.output
        projections.append(result.model_dump_json())
    else:
        # No RuntimeSecretStore or registered redaction values: arbitrary caller
        # base tokens must be private by projection, not by secret registration.
        recorder = EvidenceRecorder(run_id="launch-private", output_dir=tmp_path)
        adapter = HarnessToolAdapter(harness, run_id="launch-private", platform="windows", evidence_sink=recorder)
        tool = next(tool for tool in adapter.build_tools() if tool.name == "launch_app")
        raw = asyncio.run(tool.invoke(ToolCall(name=tool.name, arguments=step.params, call_id="launch-call")))
        result = json.loads(raw)
        assert result["status"] == "passed"
        output = result["result"]["output"]
        runner_result = adapter.runner.last_step_result
        assert runner_result is not None
        invoke = next(phase for phase in runner_result.phase_reports if phase.phase == "invoke")
        assert invoke.metadata["harness_output"] == output
        recorder.write_manifest()
        projections.extend([raw, runner_result.model_dump_json(), recorder.build_bundle().model_dump_json()])
        projections.extend(event.model_dump_json() for event in adapter.runner.events)
        projections.append(EvidenceRecorder.recover_bundle(tmp_path).model_dump_json())
        journal = tmp_path / "evidence-events.jsonl"
        assert journal.is_file()
        projections.extend(path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.suffix in {".json", ".jsonl"})

    starts = [event[1] for event in desktop.events if event[0] == "start"]
    exact_start = starts == [subprocess.list2cmdline([exe, *base, *extra])]
    assert exact_start, "Process start must retain the exact base-plus-extra argument encoding."
    base_unchanged = driver.launch_args == base
    assert base_unchanged, "Launch result projection must not mutate configured arguments."
    private_values = [value for value in base if value]
    private_absent = all(value not in text and json.dumps(value)[1:-1] not in text for text in projections for value in private_values)
    assert private_absent, "Configured base arguments leaked into launch output or durable projections."
    assert output == {"app_path": exe, "launch_arg_count": len(base) + len(extra), "window_title_re": "Demo"}


def test_cleanup_never_closes_unrelated_title_matched_hosted_app(pid_free_session) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.add_process(r"C:\Windows\System32\ApplicationFrameHost.exe", pid=300)
    desktop.add_process(r"C:\Apps\UnrelatedHostedApp.exe", pid=400)

    def start(d, _cmd):
        d.add_window(300, "Demo", handle=701)  # Actually belongs to the unrelated hosted app.
        return d.add_process(exe, pid=200, alive=False)

    desktop.on_start = start
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    assert driver._bound_handle == 701
    driver.kill_app(_pywinauto.WindowsKillAppParams())
    assert 701 in desktop.windows
    assert not any(e[0] in {"kill_process", "close_window"} for e in desktop.events)


@pytest.mark.parametrize("cleanup", ["kill_app", "close"])
def test_owned_process_cleanup_survives_missing_bound_window(pid_free_session, cleanup: str) -> None:
    desktop, driver, _now, exe = pid_free_session

    def start(d, _cmd):
        d.add_window(200, "Demo", handle=701)
        return d.add_process(exe, pid=200)

    desktop.on_start = start
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    assert driver._owns_process
    desktop.windows.pop(701)
    if cleanup == "close":
        driver.close()
    else:
        driver.kill_app(_pywinauto.WindowsKillAppParams())
    assert ("kill_process", 200) in desktop.events
    assert not desktop.processes[200]["alive"]


@pytest.mark.parametrize("verified", [True, False])
def test_launch_readiness_failure_cleans_only_independently_verified_process(pid_free_session, monkeypatch: pytest.MonkeyPatch, verified: bool) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.on_start = lambda d, _cmd: d.add_process(exe, pid=200)
    if not verified:
        monkeypatch.setattr(driver, "_process_creation_time", lambda _pid: None)
    with pytest.raises(TimeoutError, match="title_re='Demo'"):
        driver.launch_app(WindowsLaunchAppParams())
    assert desktop.processes[200]["alive"] is not verified
    assert [e for e in desktop.events if e[0] == "kill_process"] == ([("kill_process", 200)] if verified else [])


@pytest.mark.parametrize("identity", ["reused_pid", "unavailable", "predates_launch"])
def test_process_cleanup_requires_original_creation_identity(pid_free_session, monkeypatch: pytest.MonkeyPatch, identity: str) -> None:
    desktop, driver, _now, exe = pid_free_session

    def start(d, _cmd):
        d.add_window(200, "Demo", handle=701)
        return d.add_process(exe, pid=200)

    desktop.on_start = start
    if identity == "predates_launch":
        monkeypatch.setattr(driver, "_process_creation_time", lambda _pid: 1.0)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    desktop.windows.pop(701)
    if identity == "reused_pid":
        desktop.processes[200]["created"] = 2e20
    elif identity == "unavailable":
        monkeypatch.setattr(driver, "_process_creation_time", lambda _pid: None)
    if identity == "unavailable":
        with pytest.raises(PermissionError, match="identity unavailable"):
            driver.close()
        assert driver._cleanup_process_identity is not None
        # Restore metadata only after checking the failed cleanup retained ownership.
        monkeypatch.setattr(driver, "_process_creation_time", lambda _pid: 1e20)
    else:
        driver.close()
    assert desktop.processes[200]["alive"]
    assert not any(e[0] in {"kill_process", "close_window"} for e in desktop.events)


def test_failed_owned_process_cleanup_retains_identity_for_retry(pid_free_session, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.on_start = lambda d, _cmd: d.add_process(exe, pid=200)
    terminate = driver._terminate_process_identity
    monkeypatch.setattr(driver, "_terminate_process_identity", lambda *args: (_ for _ in ()).throw(PermissionError("termination denied")))
    with pytest.raises(TimeoutError):
        driver.launch_app(WindowsLaunchAppParams())
    assert driver._launched
    assert driver._owns_process
    assert desktop.processes[200]["alive"]
    monkeypatch.setattr(driver, "_terminate_process_identity", terminate)
    driver.kill_app(_pywinauto.WindowsKillAppParams())
    assert not desktop.processes[200]["alive"]


@pytest.mark.parametrize("scenario", ["verified", "reused_pid", "different_executable", "metadata_denied", "gone", "open_denied", "timeout"])
def test_native_process_termination_revalidates_same_handle_without_host_calls(monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    import sys

    events = []
    handle = object()
    exe = r"C:\Apps\Demo\demo.exe"

    def open_process(flags, inherit, pid):
        assert flags == 0x1000 | 0x0001 | 0x00100000
        assert inherit is False
        assert pid == 200
        if scenario in {"gone", "open_denied"}:
            exc = OSError("native open failure")
            exc.winerror = 87 if scenario == "gone" else 5
            raise exc
        return handle

    def times(candidate):
        assert candidate is handle
        if scenario == "metadata_denied":
            raise PermissionError("metadata denied")
        return {"CreationTime": SimpleNamespace(timestamp=lambda: 101.0 if scenario == "reused_pid" else 100.0)}

    def path(candidate, module):
        assert candidate is handle
        assert module == 0
        return r"C:\Apps\Other.exe" if scenario == "different_executable" else exe

    def terminate(candidate, exit_code):
        assert candidate is handle
        assert exit_code == 0
        events.append("terminate")

    def close(candidate):
        assert candidate is handle
        events.append("close")

    def wait(candidate, timeout):
        assert candidate is handle
        assert timeout == 5000
        return 258 if scenario == "timeout" else 0

    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(OpenProcess=open_process, TerminateProcess=terminate, CloseHandle=close))
    monkeypatch.setitem(sys.modules, "win32process", SimpleNamespace(GetProcessTimes=times, GetModuleFileNameEx=path))
    monkeypatch.setitem(sys.modules, "win32event", SimpleNamespace(WaitForSingleObject=wait, WAIT_OBJECT_0=0))
    driver = PywinautoWindowsDriver()
    try:
        if scenario in {"metadata_denied", "open_denied", "timeout"}:
            with pytest.raises((OSError, RuntimeError)):
                driver._terminate_process_identity(200, _pywinauto._normalize_windows_executable_path(exe), 100.0)
        else:
            driver._terminate_process_identity(200, _pywinauto._normalize_windows_executable_path(exe), 100.0)
    finally:
        driver.close()
    assert ("terminate" in events) is (scenario in {"verified", "timeout"})
    assert ("close" in events) is (scenario not in {"gone", "open_denied"})


@pytest.mark.parametrize("title", [None, "", "  "])
def test_pid_free_launch_requires_title_before_backend_or_start(monkeypatch: pytest.MonkeyPatch, title: str | None) -> None:
    driver = PywinautoWindowsDriver(app_path=r"C:\Apps\Demo.exe", window_title_re=title)
    monkeypatch.setattr(driver, "_application_cls", lambda: pytest.fail("backend accessed before configuration check"))
    try:
        result = driver.launch_app(WindowsLaunchAppParams())
        assert result["status"] == "failed"
        assert result["failure_category"] == "configuration_error"
    finally:
        driver.close()


@pytest.mark.parametrize("pid_lookup", ["none", "raises", "foreign", "owned"])
@pytest.mark.parametrize("backend", ["uia", "win32"])
def test_pid_free_binding_does_not_require_pid_or_executable_identity(pid_free_session, monkeypatch: pytest.MonkeyPatch, pid_lookup: str, backend: str) -> None:
    desktop, driver, _now, exe = pid_free_session
    driver.backend_kind = backend

    def start(d, _cmd):
        d.add_process(exe, pid=200)
        d.add_window(0, "Demo", handle=701)
        return 200

    def native_pid(_hwnd):
        if pid_lookup == "raises":
            raise PermissionError("PID inspection unavailable")
        return {"none": None, "foreign": 100, "owned": 200}[pid_lookup]

    desktop.on_start = start
    monkeypatch.setattr(driver, "_window_process_id", native_pid)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    assert driver._bound_handle == 701
    driver.press_key(WindowsPressKeyParams(key="1"))
    assert ("type_keys", 701, 0, "1") in desktop.events
    if pid_lookup == "owned":
        driver.close()
    else:
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            driver.close()
        assert driver._cleanup_process_identity is not None
    # Native identity, not Application.process (UIA 0), is cleanup authority.
    assert [event for event in desktop.events if event[0] == "kill_process"] == ([("kill_process", 200)] if pid_lookup == "owned" else [])
    assert not any(event[0] == "close_window" for event in desktop.events)
    if pid_lookup != "owned":
        # Release only the fake window; fixture cleanup can then use independent
        # process proof without manufacturing window attribution.
        desktop.windows.pop(701)


@pytest.mark.parametrize("launch_args", [[], ["--user-data-dir=C:\\Temp\\profile"], ["--USER-DATA-DIR", "C:\\Temp\\profile"]])
@pytest.mark.parametrize("launcher_alive", [True, False])
def test_pid_free_borrows_unique_visible_window_after_grace_without_launcher_exit(pid_free_session, launch_args, launcher_alive) -> None:
    desktop, driver, now, exe = pid_free_session
    desktop.add_process(exe, pid=300)
    borrowed = desktop.add_window(300, "Demo", handle=700)
    driver.launch_args = launch_args
    desktop.on_start = lambda d, _cmd: d.add_process(exe, pid=200, alive=launcher_alive)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    assert now[0] >= 101.5
    assert driver._bound_handle == 700
    assert driver._session_binding_mode == "borrowed"
    driver.kill_app(_pywinauto.WindowsKillAppParams())
    driver.close()
    assert not borrowed.closed
    assert desktop.processes[300]["alive"]
    assert not any(event[0] in {"kill_process", "close_window"} for event in desktop.events)


@pytest.mark.parametrize("flag", ["--NEW-WINDOW", "--New-Window=true"])
def test_pid_free_new_window_flag_never_borrows(pid_free_session, flag: str) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.add_process(exe, pid=300)
    borrowed = desktop.add_window(300, "Demo", handle=700)
    desktop.on_start = lambda d, _cmd: d.add_process(exe, pid=200, alive=False)
    with pytest.raises(TimeoutError, match="title_re='Demo'"):
        driver.launch_app(WindowsLaunchAppParams(extra_args=[flag]))
    assert not borrowed.closed
    assert not any(event[0] in {"kill_process", "close_window"} for event in desktop.events)


@pytest.mark.parametrize("pre_existing", [False, True])
def test_pid_free_multiple_ready_handles_are_ambiguous(pid_free_session, pre_existing: bool) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.add_process(exe, pid=300)

    def add_matches():
        desktop.add_window(300, "Demo A", handle=701)
        desktop.add_window(300, "Demo B", handle=702)

    if pre_existing:
        add_matches()

    def start(d, _cmd):
        if not pre_existing:
            add_matches()
        return d.add_process(exe, pid=200, alive=False)

    desktop.on_start = start
    with pytest.raises(TimeoutError, match=r"[Aa]mbiguous"):
        driver.launch_app(WindowsLaunchAppParams())
    assert driver._bound_handle is None
    assert not any(event[0] in {"set_focus", "kill_process", "close_window"} for event in desktop.events)


def test_pid_free_deduplicates_hwnd_and_new_match_beats_existing(pid_free_session, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop, driver, now, exe = pid_free_session
    desktop.add_process(exe, pid=300)
    old = desktop.add_window(300, "Demo Old", handle=700)

    def start(d, _cmd):
        d.add_window(300, "Demo New", handle=701)
        return d.add_process(exe, pid=200, alive=False)

    desktop.on_start = start
    monkeypatch.setattr(driver, "_list_top_windows", lambda **query: desktop.find_top_windows(**query) * 2)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    assert now[0] == 100.0
    assert driver._bound_handle == 701
    driver.close()
    assert not old.closed
    assert ("close_window", 701, 300) in desktop.events
    assert desktop.processes[300]["alive"]


@pytest.mark.parametrize("cleanup", ["kill_app", "close"])
@pytest.mark.parametrize("identity_change", ["pid", "path", "unavailable", "unavailable_path", "missing_window_identity"])
def test_pid_free_cleanup_rechecks_native_identity(pid_free_session, monkeypatch: pytest.MonkeyPatch, identity_change: str, cleanup: str) -> None:
    desktop, driver, _now, exe = pid_free_session

    def start(d, _cmd):
        d.add_window(200, "Demo", handle=701)
        return d.add_process(exe, pid=200)

    desktop.on_start = start
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    process_identity = driver._cleanup_process_identity
    window_identity = driver._cleanup_window_identity
    assert process_identity is not None
    if identity_change == "pid":
        monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: 100)
    elif identity_change == "path":
        desktop.processes[200]["exe"] = r"C:\Apps\Other.exe"
    elif identity_change == "unavailable":
        monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: None)
    elif identity_change == "unavailable_path":
        monkeypatch.setattr(driver, "_process_executable_path", lambda _pid: None)
    else:
        driver._cleanup_window_identity = None
    if cleanup == "close":
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            driver.close()
    else:
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            driver.kill_app(_pywinauto.WindowsKillAppParams())
    assert desktop.processes[200]["alive"]
    assert not any(event[0] in {"kill_process", "close_window"} for event in desktop.events)
    assert driver._launched
    assert driver._owns_process
    assert driver._cleanup_process_identity == process_identity
    monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: desktop.windows[hwnd].process_id)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)
    desktop.processes[200]["exe"] = exe
    driver._cleanup_window_identity = window_identity
    assert driver.kill_app(_pywinauto.WindowsKillAppParams())["status"] == "passed"
    assert not desktop.processes[200]["alive"]
    assert driver._cleanup_process_identity is None


@pytest.mark.parametrize("metadata", ["verified", "no_native_pid", "no_process_path", "no_process_enumeration"])
def test_pid_free_windowless_resident_process_never_becomes_owned(pid_free_session, monkeypatch: pytest.MonkeyPatch, metadata: str) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.add_process(exe, pid=300)

    def start(d, _cmd):
        d.add_window(300, "Demo", handle=701)
        # A launcher may report an already running process; start() is not ownership.
        return 300

    desktop.on_start = start
    if metadata == "no_native_pid":
        monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: None)
    elif metadata == "no_process_path":
        monkeypatch.setattr(driver, "_process_executable_path", lambda _pid: None)
    elif metadata == "no_process_enumeration":
        monkeypatch.setattr(driver, "_list_process_ids", list)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    assert driver._bound_handle == 701
    assert not driver._owns_process
    driver.kill_app(_pywinauto.WindowsKillAppParams())
    driver.close()
    assert desktop.processes[300]["alive"]
    assert not any(event[0] == "kill_process" for event in desktop.events)
    assert (701 not in desktop.windows) is (metadata in {"verified", "no_process_enumeration"})


def test_pid_free_owned_cleanup_is_independent_of_unrelated_windowless_process_inspection(pid_free_session, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop, driver, _now, exe = pid_free_session
    desktop.add_process(r"C:\Apps\Elevated.exe", pid=400)
    original_path = desktop.process_executable

    def process_path(pid):
        if pid == 400:
            raise PermissionError("unrelated elevated process")
        return original_path(pid)

    def start(d, _cmd):
        d.add_window(200, "Demo", handle=701)
        return d.add_process(exe, pid=200)

    desktop.on_start = start
    monkeypatch.setattr(driver, "_process_executable_path", process_path)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    driver.close()
    assert ("kill_process", 200) in desktop.events
    assert not desktop.processes[200]["alive"]
    assert desktop.processes[400]["alive"]


@pytest.mark.parametrize("owns_process", [False, True])
@pytest.mark.parametrize("uncertainty", ["pid", "unavailable", "sdk_pid", "path", "unavailable_path"])
def test_pid_free_cleanup_rechecks_identity_after_sdk_reconnect(pid_free_session, monkeypatch: pytest.MonkeyPatch, owns_process: bool, uncertainty: str) -> None:
    desktop, driver, _now, exe = pid_free_session
    if not owns_process:
        desktop.add_process(exe, pid=200)

    def start(d, _cmd):
        d.add_window(200, "Demo", handle=701)
        if owns_process:
            d.add_process(exe, pid=200)
        return 200

    desktop.on_start = start
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    process_identity = driver._cleanup_process_identity
    base_app = desktop.make_app_cls()

    class _ChangedIdentityApp(base_app):
        def connect(self, **kwargs):
            result = super().connect(**kwargs)
            if uncertainty == "pid":
                desktop.windows[701].process_id = 100
            elif uncertainty == "unavailable":
                monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: None)
            elif uncertainty == "sdk_pid":
                result.process = 100
                # The window-only cleanup path does not trust SDK process metadata.
                if not owns_process:
                    monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: None)
            elif uncertainty == "path":
                desktop.processes[200]["exe"] = r"C:\Apps\Other.exe"
            else:
                monkeypatch.setattr(driver, "_process_executable_path", lambda _pid: None)
            return result

    monkeypatch.setattr(driver, "_application_cls", lambda: _ChangedIdentityApp)
    if owns_process:
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            driver.close()
        assert driver._launched
        assert driver._cleanup_process_identity == process_identity
    else:
        driver.close()
    assert desktop.processes[200]["alive"]
    assert not any(event[0] in {"kill_process", "close_window"} for event in desktop.events)
    if owns_process:
        monkeypatch.setattr(driver, "_application_cls", lambda: base_app)
        monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: desktop.windows[hwnd].process_id)
        monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)
        desktop.windows[701].process_id = 200
        desktop.processes[200]["exe"] = exe
        assert driver.kill_app(_pywinauto.WindowsKillAppParams())["status"] == "passed"
        assert not desktop.processes[200]["alive"]
        assert driver._cleanup_process_identity is None


def test_pid_free_rebinds_replacement_hwnd_without_pid_inspection(pid_free_session, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop, driver, _now, exe = pid_free_session

    def start(d, _cmd):
        d.add_window(0, "Demo Splash", handle=701)
        return d.add_process(exe, pid=200)

    desktop.on_start = start
    monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: None)
    assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
    desktop.windows.pop(701)
    desktop.add_window(0, "Demo Main", handle=702)
    driver.press_key(WindowsPressKeyParams(key="2"))
    assert driver._bound_handle == 702
    assert ("type_keys", 702, 0, "2") in desktop.events
    with pytest.raises(RuntimeError, match="cleanup is incomplete"):
        driver.close()
    assert driver._cleanup_process_identity is not None
    assert not any(event[0] in {"kill_process", "close_window"} for event in desktop.events)
    desktop.windows.pop(702)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_pid_free_title_only_attachment_is_unique_and_borrowed(pid_free_session, monkeypatch: pytest.MonkeyPatch, ambiguous: bool) -> None:
    desktop, driver, _now, _exe = pid_free_session
    driver.app_path = None
    desktop.add_window(0, "Demo", handle=701)
    if ambiguous:
        desktop.add_window(0, "Demo Other", handle=702)
    monkeypatch.setattr(driver, "_window_process_id", lambda _hwnd: pytest.fail("title attachment must not inspect PID"))
    if ambiguous:
        with pytest.raises(RuntimeError, match="Ambiguous"):
            driver.press_key(WindowsPressKeyParams(key="2"))
    else:
        assert driver.press_key(WindowsPressKeyParams(key="2"))["status"] == "passed"
        assert ("type_keys", 701, 0, "2") in desktop.events
    driver.close()
    assert not any(event[0] in {"kill_process", "close_window"} for event in desktop.events)
    assert [e for e in desktop.events if e[0] == "kill_process"] == []


def test_pywinauto_driver_uwp_host_frame_selects_explicit_title_among_other_new_uwp(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = _make_uwp_fake_desktop()
    uwp_target_exe = r"C:\Program Files\WindowsApps\Microsoft.WindowsNotepad\Notepad.exe"
    other_uwp_exe = r"C:\Program Files\WindowsApps\Microsoft.WindowsStore\WinStore.App.exe"
    frame_host_exe = r"C:\Windows\System32\ApplicationFrameHost.exe"

    host_pid = desktop.add_process(frame_host_exe, pid=500)
    resident_target_pid = desktop.add_process(uwp_target_exe, pid=520)
    desktop.add_window(host_pid, "Existing Notepad", handle=901)
    core_window_pids: dict[int, list[int]] = {901: [resident_target_pid]}

    def on_start(d: Any, _cmd: str) -> int:
        launcher_pid = d.add_process(uwp_target_exe, pid=521, alive=False)
        unrelated_pid = d.add_process(other_uwp_exe, pid=530, alive=True)
        # Unrelated new UWP window appears first in enumeration order; target-exe window appears second.
        d.add_window(host_pid, "Microsoft Store", handle=903)
        d.add_window(host_pid, "Untitled - Notepad", handle=902)
        core_window_pids[903] = [unrelated_pid]
        core_window_pids[902] = [resident_target_pid]
        return launcher_pid

    desktop.on_start = on_start
    driver = PywinautoWindowsDriver(app_path=uwp_target_exe, window_title_re=".*Notepad")
    monkeypatch.setattr(driver, "_application_cls", desktop.make_app_cls)
    monkeypatch.setattr(driver, "_list_top_windows", desktop.find_top_windows)
    monkeypatch.setattr(driver, "_list_process_ids", desktop.alive_pids)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)
    monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: desktop.windows[hwnd].process_id)

    try:
        assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
        assert driver._bound_handle == 902
    finally:
        driver.close()

    assert 901 in desktop.windows
    assert 903 in desktop.windows
    assert 902 in desktop.windows


@pytest.mark.parametrize(
    "scenario",
    ["no_core_window", "host_pid_only", "pre_existing_backing_pid", "ambiguous_new_backing_pids"],
)
def test_pywinauto_driver_rejects_uwp_launch_without_title_regardless_of_core_pid(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    desktop = _make_uwp_fake_desktop()
    calc_exe = r"C:\Windows\System32\calc.exe"
    settings_exe = r"C:\Windows\ImmersiveControlPanel\SystemSettings.exe"
    store_exe = r"C:\Program Files\WindowsApps\Microsoft.WindowsStore\WinStore.App.exe"
    calc_app_exe = r"C:\Program Files\WindowsApps\Microsoft.WindowsCalculator\CalculatorApp.exe"
    frame_host_exe = r"C:\Windows\System32\ApplicationFrameHost.exe"

    host_pid = desktop.add_process(frame_host_exe, pid=500)
    settings_pid = desktop.add_process(settings_exe, pid=510)
    desktop.add_window(host_pid, "Settings", handle=901)
    core_window_pids: dict[int, list[int]] = {901: [settings_pid]}

    driver = PywinautoWindowsDriver(app_path=calc_exe, window_title_re=None)
    monkeypatch.setattr(driver, "_application_cls", desktop.make_app_cls)
    monkeypatch.setattr(driver, "_list_top_windows", desktop.find_top_windows)
    monkeypatch.setattr(driver, "_list_process_ids", desktop.alive_pids)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)

    driver._launched = True
    driver._launched_pid = 501
    driver._pre_existing_handles = {901}
    driver._pre_existing_pids = set()
    driver._pre_existing_all_pids = {host_pid, settings_pid}

    if scenario == "no_core_window":
        desktop.add_window(host_pid, "Mystery Host Window", handle=902)
        core_window_pids[902] = []
    elif scenario == "host_pid_only":
        desktop.add_window(host_pid, "Host Owned CoreWindow", handle=902)
        core_window_pids[902] = [host_pid]
    elif scenario == "pre_existing_backing_pid":
        desktop.add_window(host_pid, "Settings Subwindow", handle=902)
        core_window_pids[902] = [settings_pid]
    elif scenario == "ambiguous_new_backing_pids":
        calc_app_pid = desktop.add_process(calc_app_exe, pid=502, alive=True)
        store_pid = desktop.add_process(store_exe, pid=503, alive=True)
        desktop.add_window(host_pid, "Calculator", handle=902)
        desktop.add_window(host_pid, "Microsoft Store", handle=903)
        core_window_pids[902] = [calc_app_pid]
        core_window_pids[903] = [store_pid]

    try:
        with pytest.raises(LookupError, match="window_title_re"):
            driver._select_target_window(desktop.make_app_cls(), wait_for="exists visible")
    finally:
        driver.close()


def test_pywinauto_driver_uwp_host_frame_respects_explicit_window_title_re_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = _make_uwp_fake_desktop()
    calc_exe = r"C:\Windows\System32\calc.exe"
    store_exe = r"C:\Program Files\WindowsApps\Microsoft.WindowsStore\WinStore.App.exe"
    frame_host_exe = r"C:\Windows\System32\ApplicationFrameHost.exe"

    host_pid = desktop.add_process(frame_host_exe, pid=500)
    desktop.add_process(store_exe, pid=530, alive=True)
    desktop.add_window(host_pid, "Microsoft Store", handle=902)

    driver = PywinautoWindowsDriver(app_path=calc_exe, window_title_re=r".*(?:Calculator|计算器).*")
    monkeypatch.setattr(driver, "_application_cls", desktop.make_app_cls)
    monkeypatch.setattr(driver, "_list_top_windows", desktop.find_top_windows)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)

    driver._launched = True
    driver._launched_pid = 501
    driver._pre_existing_handles = set()
    driver._pre_existing_pids = set()
    driver._pre_existing_all_pids = {host_pid}

    try:
        with pytest.raises(LookupError, match="No visible top-level window matched"):
            driver._select_target_window(desktop.make_app_cls(), wait_for="exists visible")
    finally:
        driver.close()


def test_pywinauto_driver_uwp_host_frame_allows_title_fallback_when_explicit_title_re_set(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = _make_uwp_fake_desktop()
    calc_exe = r"C:\Windows\System32\calc.exe"
    frame_host_exe = r"C:\Windows\System32\ApplicationFrameHost.exe"

    host_pid = desktop.add_process(frame_host_exe, pid=500)
    settings_win = desktop.add_window(host_pid, "Settings", handle=901)

    def on_start(d: Any, _cmd: str) -> int:
        stub_pid = d.add_process(calc_exe, pid=501, alive=False)
        d.add_window(host_pid, "Calculator", handle=902)
        return stub_pid

    desktop.on_start = on_start
    driver = PywinautoWindowsDriver(app_path=calc_exe, window_title_re=r".*(?:Calculator|计算器).*")
    monkeypatch.setattr(driver, "_application_cls", desktop.make_app_cls)
    monkeypatch.setattr(driver, "_list_top_windows", desktop.find_top_windows)
    monkeypatch.setattr(driver, "_list_process_ids", desktop.alive_pids)
    monkeypatch.setattr(driver, "_process_executable_path", desktop.process_executable)
    monkeypatch.setattr(driver, "_window_process_id", lambda hwnd: desktop.windows[hwnd].process_id)

    try:
        assert driver.launch_app(WindowsLaunchAppParams())["status"] == "passed"
        assert driver._bound_handle == 902
        assert driver._owns_process is False
    finally:
        driver.close()

    assert desktop.processes[host_pid]["alive"] is True
    assert settings_win.closed is False
    assert 902 in desktop.windows
