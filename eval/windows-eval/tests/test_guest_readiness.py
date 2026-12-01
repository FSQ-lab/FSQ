# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import sys
from types import SimpleNamespace
from unittest import mock

import pytest
from guest_readiness import check_guest_readiness


@pytest.fixture
def guest(monkeypatch):
    guard = mock.Mock()
    image = mock.Mock(size=(1280, 720))
    grab = mock.Mock(return_value=image)
    desktop = mock.Mock()
    desktop.return_value.windows.return_value = [object()]
    monkeypatch.setattr("guest_readiness.require_guest", guard)
    monkeypatch.setitem(sys.modules, "PIL", SimpleNamespace(ImageGrab=SimpleNamespace(grab=grab)))
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=desktop))
    return guard, image, grab, desktop


def test_guest_screenshot_and_uia_verified_without_input(tmp_path, guest):
    _, image, grab, desktop = guest
    target = tmp_path / "guest-readiness.png"
    result = check_guest_readiness(target)
    assert result == {"status": "ready", "screenshot": target.name, "width": 1280, "height": 720, "uia_window_count": 1}
    grab.assert_called_once_with()
    desktop.assert_called_once_with(backend="uia")
    image.save.assert_called_once_with(target, format="PNG")
    image.close.assert_called_once()


def test_host_guard_runs_before_any_capture(tmp_path, guest):
    guard, _, grab, desktop = guest
    guard.side_effect = RuntimeError("Not a guest")
    with pytest.raises(RuntimeError, match="Not a guest"):
        check_guest_readiness(tmp_path / "image.png")
    grab.assert_not_called()
    desktop.assert_not_called()


def test_capture_failure_is_not_readiness_success(tmp_path, guest):
    _, _, grab, desktop = guest
    grab.side_effect = OSError("Guest capture failed")
    with pytest.raises(OSError):
        check_guest_readiness(tmp_path / "image.png")
    desktop.assert_not_called()


def test_uia_failure_is_not_readiness_success(tmp_path, guest):
    _, _, _, desktop = guest
    desktop.return_value.windows.side_effect = PermissionError("Guest UIA unavailable")
    with pytest.raises(PermissionError):
        check_guest_readiness(tmp_path / "image.png")


def test_invalid_capture_is_closed_and_rejected(tmp_path, guest):
    _, image, _, desktop = guest
    image.size = (0, 720)
    with pytest.raises(RuntimeError, match="dimensions"):
        check_guest_readiness(tmp_path / "image.png")
    image.close.assert_called_once()
    desktop.assert_not_called()


def test_empty_guest_uia_is_rejected(tmp_path, guest):
    _, _, _, desktop = guest
    desktop.return_value.windows.return_value = []
    with pytest.raises(RuntimeError, match="UI Automation"):
        check_guest_readiness(tmp_path / "image.png")
