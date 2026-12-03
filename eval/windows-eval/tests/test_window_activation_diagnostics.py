# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import ctypes
import hashlib
import json
from types import SimpleNamespace
from unittest import mock

import pytest
from native_rules import NativeEnvironment, evaluate
from rule_support import BlockedRule


@pytest.fixture
def window_api(monkeypatch):
    target = 101
    foreground = 0x1000000CA
    names = {target: "Customers.xlsx - LibreOffice Calc", foreground: "Format Cells"}
    classes = {target: "SALFRAME", foreground: "SALSUBFRAME"}
    processes = {target: 8448, foreground: 8448}

    def text(hwnd, buffer, _):
        buffer.value = names[hwnd]
        return len(buffer.value)

    def class_name(hwnd, buffer, _):
        buffer.value = classes[hwnd]
        return len(buffer.value)

    def process_id(hwnd, pointer):
        ctypes.cast(pointer, ctypes.POINTER(ctypes.c_ulong)).contents.value = processes[hwnd]
        return 42

    user = SimpleNamespace(
        GetWindowTextLengthW=mock.Mock(side_effect=lambda hwnd: len(names[hwnd])),
        GetWindowTextW=mock.Mock(side_effect=text),
        GetClassNameW=mock.Mock(side_effect=class_name),
        GetWindowThreadProcessId=mock.Mock(side_effect=process_id),
        GetWindow=mock.Mock(side_effect=lambda hwnd, _: target if hwnd == foreground else None),
        IsWindow=mock.Mock(side_effect=lambda hwnd: hwnd in names),
        ShowWindow=mock.Mock(return_value=True),
        GetForegroundWindow=mock.Mock(return_value=foreground),
        EnumWindows=mock.Mock(side_effect=lambda callback, _: callback(target, 0)),
    )
    dll = mock.Mock(return_value=user)
    monkeypatch.setattr("native_rules.ctypes.WinDLL", dll, raising=False)
    monkeypatch.setattr("native_rules.ctypes.WINFUNCTYPE", lambda *_: lambda callback: callback, raising=False)
    monkeypatch.setattr("native_rules.time.sleep", mock.Mock())
    monkeypatch.setattr("native_rules.require_guest", lambda: None)
    return SimpleNamespace(user=user, dll=dll, target=target, foreground=foreground, names=names)


def test_activation_failure_captures_actual_foreground_and_target(tmp_path, window_api):
    with pytest.raises(BlockedRule, match="required_guest_window_not_active") as caught:
        NativeEnvironment(tmp_path / "cache").activate("Customers.xlsx", strict=True)
    details = caught.value.details
    assert details["requested_window_name"] == "Customers.xlsx"
    assert details["matching_window_count"] == 1
    assert details["target_window"]["hwnd"] == window_api.target
    assert details["target_window"]["title"] == "Customers.xlsx - LibreOffice Calc"
    foreground = details["foreground_window"]
    assert foreground["hwnd"] == window_api.foreground
    assert foreground["title"] == "Format Cells"
    assert foreground["class_name"] == "SALSUBFRAME"
    assert foreground["process_id"] == 8448
    assert foreground["owner_hwnd"] == window_api.target
    assert foreground["is_window"] is True
    window_api.user.GetForegroundWindow.assert_called_once_with()
    assert json.loads(json.dumps(details)) == details


@pytest.mark.parametrize("foreground", [None, 202])
def test_missing_or_disappeared_foreground_is_explicit(tmp_path, window_api, foreground):
    window_api.user.GetForegroundWindow.return_value = foreground
    with pytest.raises(BlockedRule, match="required_guest_window_not_active") as caught:
        NativeEnvironment(tmp_path / "cache").activate("Customers.xlsx", strict=True)
    snapshot = caught.value.details["foreground_window"]
    assert snapshot["hwnd"] == foreground
    assert snapshot["is_window"] is False
    assert snapshot["title"] is None


def test_unavailable_metadata_does_not_replace_activation_error(tmp_path, window_api):
    window_api.user.GetClassNameW.return_value = 0
    window_api.user.GetClassNameW.side_effect = None
    window_api.user.GetWindowThreadProcessId.return_value = 0
    window_api.user.GetWindowThreadProcessId.side_effect = None
    with pytest.raises(BlockedRule, match="required_guest_window_not_active") as caught:
        NativeEnvironment(tmp_path / "cache").activate("Customers.xlsx", strict=True)
    snapshot = caught.value.details["foreground_window"]
    assert snapshot["class_name"] is None and snapshot["process_id"] is None
    assert snapshot["unavailable_fields"] == ["class_name", "process_id"]


@pytest.mark.parametrize("enumeration_ok", [True, False])
def test_missing_target_still_records_foreground(tmp_path, window_api, enumeration_ok):
    window_api.user.EnumWindows.side_effect = None
    window_api.user.EnumWindows.return_value = enumeration_ok
    with pytest.raises(BlockedRule, match="required_guest_window_not_found") as caught:
        NativeEnvironment(tmp_path / "cache").activate("missing", strict=True)
    assert caught.value.details["target_window"] is None
    assert caught.value.details["matching_window_count"] == 0
    assert caught.value.details["foreground_window"]["title"] == "Format Cells"
    assert caught.value.details["enumeration_succeeded"] is enumeration_ok


def test_matching_foreground_retains_original_success(tmp_path, window_api):
    window_api.user.GetForegroundWindow.return_value = window_api.target
    assert NativeEnvironment(tmp_path / "cache").activate("Customers.xlsx", strict=True) is None
    assert window_api.user.ShowWindow.call_args_list == [mock.call(window_api.target, 6), mock.call(window_api.target, 9)]
    window_api.user.GetClassNameW.assert_not_called()


def test_non_strict_activation_does_not_add_focus_checks(tmp_path, window_api):
    NativeEnvironment(tmp_path / "cache").activate("Customers.xlsx")
    window_api.user.ShowWindow.assert_not_called()
    window_api.user.GetForegroundWindow.assert_not_called()


def test_activation_guest_guard_runs_before_any_win32_call(tmp_path, monkeypatch, window_api):
    monkeypatch.setattr("native_rules.require_guest", mock.Mock(side_effect=BlockedRule("guest_required")))
    with pytest.raises(BlockedRule, match="guest_required"):
        NativeEnvironment(tmp_path / "cache").activate("Customers.xlsx", strict=True)
    window_api.dll.assert_not_called()


def test_evaluator_persists_window_details_without_scoring(tmp_path, window_api):
    env = NativeEnvironment(tmp_path / "cache")
    env.get = mock.Mock(side_effect=AssertionError("Must not score after activation failure"))
    evaluator = {
        "postconfig": [{"type": "activate_window", "parameters": {"window_name": "Customers.xlsx", "strict": True}}],
        "func": "exact_match",
        "result": {"type": "rule", "rules": {"expected": "x"}},
        "expected": {"type": "rule", "rules": {"expected": "x"}},
    }
    result = evaluate(evaluator, env)
    assert result["status"] == "blocked_rule" and result["score"] is None
    error = result["errors"][0]
    assert error["stage"] == "postconfig" and error["reason"] == "required_guest_window_not_active"
    assert error["details"]["foreground_window"]["hwnd"] == window_api.foreground
    env.get.assert_not_called()


@pytest.mark.parametrize("details", [None, {"foreground_window": {"hwnd": 202, "title": "Format Cells"}}])
def test_guest_runner_preserves_optional_blocked_details(tmp_path, monkeypatch, details):
    import guest_runner

    case = tmp_path / "case.json"
    case.write_text(json.dumps({"id": "fixture"}), encoding="utf-8")
    monkeypatch.setattr(guest_runner, "CASES", tmp_path)
    monkeypatch.setattr(guest_runner, "EXCHANGE", tmp_path)
    monkeypatch.setattr(guest_runner, "case_coverage", lambda _: {"fully_supported": True})
    blocked = BlockedRule("required_guest_window_not_active", details=details)
    monkeypatch.setattr(guest_runner, "check_guest_readiness", mock.Mock(side_effect=blocked))
    monkeypatch.setattr(guest_runner, "stage_guest_configuration", mock.Mock(side_effect=AssertionError("Must not stage credentials")))
    monkeypatch.setattr(guest_runner.subprocess, "Popen", mock.Mock(side_effect=AssertionError("Must not launch any process")))
    monkeypatch.setattr(guest_runner, "require_guest", lambda: None)
    result = guest_runner.run_case({"case_relative": case.name, "case_sha256": hashlib.sha256(case.read_bytes()).hexdigest()})
    assert result["status"] == "blocked_guest" and result["score"] is None
    error = result["errors"][0]
    if details is None:
        assert "details" not in error
    else:
        assert error["details"] == details
