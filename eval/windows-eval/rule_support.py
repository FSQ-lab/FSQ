# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Lazy generic-library access; never import upstream WAA executable Python."""

from __future__ import annotations

import importlib


class BlockedRule(RuntimeError):
    def __init__(self, reason, category="implementation", *, details=None):
        self.reason = reason
        self.category = category
        self.details = details
        super().__init__(reason)


GENERIC_LIBRARIES = {
    "docx",
    "odf.opendocument",
    "odf.text",
    "rapidfuzz.fuzz",
    "openpyxl",
    "pandas",
    "PyPDF2",
    "PIL.Image",
    "numpy",
    "skimage.metrics",
    "cv2",
    "imagehash",
    "librosa",
    "fastdtw",
    "scipy.spatial.distance",
    "playwright.sync_api",
    "formulas",
    "comtypes.client",
    "win32security",
    "ntsecuritycon",
    "send2trash",
    "fitz",
    "py7zr",
    "LnkParse3",
    "psutil",
}


def optional(name):
    if name not in GENERIC_LIBRARIES:
        raise BlockedRule("library_not_authorized:" + name)
    try:
        return importlib.import_module(name)
    except (ImportError, OSError) as error:
        raise BlockedRule("optional_library_unavailable:" + name + ":" + type(error).__name__, "environment") from None
