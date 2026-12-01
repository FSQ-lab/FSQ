# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""The original Paint pixel-range/centroid predicate, not a new vision metric."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from rule_support import optional

GETTERS = {"is_red_circle_present_on_canvas", "image_dimension_matches_input"}


def get(kind, config):
    if not config["filepath"]:
        return False
    image = optional("PIL.Image")
    if kind == "image_dimension_matches_input":
        if not config["width"] or not config["height"]:
            return False
        with image.open(config["filepath"]) as picture:
            return picture.width == float(config["width"]) and picture.height == float(config["height"])
    try:
        content = Path(config["filepath"]).read_bytes()
    except FileNotFoundError:
        return 0  # Reference get_file -> None -> find_red_circle returns a genuine zero.
    if not content:
        return 0
    np = optional("numpy")
    pixels = np.array(image.open(BytesIO(content)).convert("RGB"))
    red = ((pixels >= np.array([150, 0, 0])) & (pixels <= np.array([255, 100, 100]))).all(axis=-1)
    white = ((pixels >= np.array([200, 200, 200])) & (pixels <= np.array([255, 255, 255]))).all(axis=-1)
    rows, cols = np.where(red)
    if rows.size == 0:
        return False
    x, y = np.mean(cols), np.mean(rows)
    radius = int(np.mean(np.sqrt((cols - x) ** 2 + (rows - y) ** 2)))
    interior = white[int(y - radius) : int(y + radius), int(x - radius) : int(x + radius)]
    return bool(interior.size and np.sum(interior) / interior.size > 0.8)
