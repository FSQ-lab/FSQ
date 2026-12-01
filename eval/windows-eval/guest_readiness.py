# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read-only screenshot and UI Automation checks, restricted to the guest."""

from __future__ import annotations

from native_rules import require_guest


def check_guest_readiness(screenshot):
    require_guest()
    from PIL import ImageGrab
    from pywinauto import Desktop

    image = ImageGrab.grab()
    try:
        width, height = image.size
        if width <= 0 or height <= 0:
            raise RuntimeError("Guest screenshot has invalid dimensions")
        image.save(screenshot, format="PNG")
    finally:
        image.close()
    windows = Desktop(backend="uia").windows()
    if not windows:
        raise RuntimeError("Guest UI Automation did not enumerate any desktop windows")
    return {"status": "ready", "screenshot": screenshot.name, "width": width, "height": height, "uia_window_count": len(windows)}
