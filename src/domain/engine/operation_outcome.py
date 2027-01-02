# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The outcome record of a failed folder script.

The script prints the record as the last line of its output. The engine stores that output
in the done marker with its own credentials, so a refused upload cannot lose the record.
The output of every tool goes through OUTPUT_LIMITER, which never prints one.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from src.core.errors import MalformedResultError, TriggerMismatchError
from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.engine.output_limit import OUTCOME_TAG
from src.domain.engine.result import parse_result

_COMMAND_SUCCEEDED = "command succeeded, evidence incomplete"
_SAVING_OUTPUT = "saving output"
_PLAN_UPLOAD = "plan upload"
# Each stage that a record can name, with the saved files of its output.
_STAGE_FILES: dict[str, tuple[str, ...]] = {
    "setup": (),
    "init": ("init.out",),
    "validate": ("validate.out",),
    "pinned plan download": (),
    "plan": ("tf/plan.out", "destroy.plan.out"),
    "show": ("plan-show.out",),
    "apply": ("apply.out",),
    "destroy": ("destroy.out",),
    _PLAN_UPLOAD: (),
    "plan checks": (),
    "scan": (),
    _SAVING_OUTPUT: (),
}


@dataclass(frozen=True)
class OperationOutcome:
    """How a failed script ended. ``command_exit`` is None when the main command did not run."""

    stage: str
    exit: int
    command_exit: int | None
    upload_exit: int
    cut: bool

    @property
    def command_succeeded(self) -> bool:
        """True when only the upload or the saving of files went wrong."""
        return self.command_exit == 0 and (self.exit == 0 or self.stage in {_PLAN_UPLOAD, _SAVING_OUTPUT})

    @property
    def stage_files(self) -> tuple[str, ...]:
        """The saved output of the failed stage. A plan has one of its two names."""
        return _STAGE_FILES[self.stage]

    def failure(self) -> str:
        """Name the failed stage without quoting any output."""
        if self.exit:
            return f"{self.stage} failed with exit code {self.exit}"
        return f"artifact upload failed with exit code {self.upload_exit}"


def _exit_code(value: object, *, optional: bool = False) -> bool:
    return (optional and value is None) or (type(value) is int and 0 <= value <= 255)


def _parse_record(line: str) -> OperationOutcome | None:
    try:
        payload = json.loads(line)
    except (json.JSONDecodeError, RecursionError):
        return None
    # The script prints one exact form. Any other spelling of the same JSON is not its own.
    if not isinstance(payload, dict) or json.dumps(payload, separators=(",", ":")) != line:
        return None
    fields = payload.get(OUTCOME_TAG)
    if len(payload) != 1 or not isinstance(fields, dict):
        return None
    if tuple(fields) != ("stage", "exit", "command_exit", "upload_exit", "cut"):
        return None
    if (
        fields["stage"] not in _STAGE_FILES
        or not _exit_code(fields["exit"])
        or not _exit_code(fields["command_exit"], optional=True)
        or not _exit_code(fields["upload_exit"])
        or type(fields["cut"]) is not bool
    ):
        return None
    return OperationOutcome(**fields)


def read_operation_outcome(marker: object, execution_id: str) -> OperationOutcome | None:
    """Return the record of a failed script, or None when the marker does not prove one.

    A script that the engine stopped has an engine error and no record of its own, whatever
    its last line says. The exit code that the engine saw must be the one the record implies.
    """
    try:
        result = parse_result(marker, execution_id)
    except (MalformedResultError, TriggerMismatchError):
        return None
    if result.succeeded or not result.steps or not isinstance(marker, dict) or "error" in marker:
        return None
    output = marker["steps"][0]["output"]
    outcome = _parse_record(output.removesuffix("\n").rpartition("\n")[2])
    if outcome is None or (outcome.exit or outcome.upload_exit) != result.steps[0]["exit_code"]:
        return None
    return outcome


def incomplete_evidence(detail: object) -> str:
    """Say that the command succeeded and name what went wrong after it."""
    text = f"{_COMMAND_SUCCEEDED}: {detail}" if isinstance(detail, str) and detail.strip() else _COMMAND_SUCCEEDED
    bounded = redact_and_bound_terminal_evidence(text)
    if not isinstance(bounded, str):
        raise TypeError("terminal error redactor must return a string")
    return bounded
