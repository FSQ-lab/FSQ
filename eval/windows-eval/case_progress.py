# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Bounded eval-only phase history, separate from test verdicts and liveness."""

from __future__ import annotations

import copy
import logging
import time
from datetime import UTC, datetime

from output_layout import write_json

PHASES = {"preparing", "setup", "fsq", "evidence_export", "eval", "cleanup", "finished"}
STATUSES = {"running", "completed", "failed", "blocked", "cancelled"}
FACTS = {"fsq_exit_code", "eval_status", "score", "outcome", "failure_stage", "error_type", "evidence_status", "cleanup_status"}


class CaseProgress:
    def __init__(self, directory, spec):
        self.directory = directory
        self.started = time.monotonic()
        self.data = {
            "schema_version": "waa.case-progress/v1",
            **{key: spec.get(key) for key in ("case_id", "domain", "case_sha256", "sandbox_id")},
            "started_at": datetime.now(UTC).isoformat(),
            "sequence": 0,
            "history": [],
            "publication_errors": [],
        }

    def record(self, phase, status, **facts):
        if phase not in PHASES or status not in STATUSES or facts.keys() - FACTS:
            raise ValueError("Invalid case progress phase, status or fields")
        now = datetime.now(UTC).isoformat()
        if self.data.get("phase") != phase:
            self.data["phase_started_at"] = now
        sequence = self.data["sequence"] + 1
        event = {"sequence": sequence, "phase": phase, "status": status, "at": now, **facts}
        self.data.update(sequence=sequence, phase=phase, phase_status=status, updated_at=now, elapsed_seconds=round(time.monotonic() - self.started, 3), **facts)
        self.data["history"].append(event)
        try:
            write_json(self.directory / "case-status.json", self.data)
        except OSError as error:
            self.data["publication_errors"].append({"phase": phase, "exception": type(error).__name__, "errno": error.errno, "winerror": getattr(error, "winerror", None)})
            logging.getLogger(__name__).error("Case progress publication failed during %s (%s)", phase, type(error).__name__)

    def snapshot(self):
        return copy.deepcopy(self.data)
