# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Sanitized actionable diagnostics; never serialize arbitrary exception/output text."""

from __future__ import annotations


class SandboxFailure(RuntimeError):
    def __init__(self, stage, code, action, **details):
        self.evidence = {"stage": stage, "code": code, "action": action, "details": details}
        self.cleanup = "no_session_created"
        super().__init__(code)


def error_evidence(error, stage="execution"):
    if isinstance(error, SandboxFailure):
        return {**error.evidence, "cleanup": error.cleanup}
    evidence = {
        "stage": stage,
        "code": type(error).__name__,
        "action": "Check the recorded stage, required paths and owned session request; do not retry an uncertain session.",
        "cleanup": "no_session_created",
    }
    if isinstance(error, OSError):
        evidence["details"] = {"errno": error.errno, "winerror": getattr(error, "winerror", None)}
    return evidence
