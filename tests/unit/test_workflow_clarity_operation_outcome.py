# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which outcome records are trusted, and which captured output may be quoted."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from src.domain.engine.operation_outcome import OperationOutcome, read_operation_outcome
from src.domain.engine.output_limit import OUTPUT_CUT, OUTPUT_LIMITER, SAVING_FILES, quotable_output
from src.domain.engine.result import parse_result

_ID = "run.folder.0"
_FIELDS = {"stage": "apply", "exit": 1, "command_exit": 1, "upload_exit": 0, "cut": False}


def _line(**changes) -> str:
    return json.dumps({"openci_tf_outcome": {**_FIELDS, **changes}}, separators=(",", ":"))


def _marker(output: str, *, code: int = 1, **changes) -> dict:
    step = {"step_name": "step-0", "status": "failed", "exit_code": code, "duration_seconds": 1, "output": output}
    return {"trigger_id": _ID, "status": "failed", "steps": [step], **changes}


def test_the_last_line_of_a_failed_script_is_its_record():
    assert read_operation_outcome(_marker(f"text\n\n{_line()}\n"), _ID) == OperationOutcome("apply", 1, 1, 0, False)


@pytest.mark.parametrize("marker", [
    {},
    [],
    None,
    _marker("text\n"),
    _marker(f"{_line()}\nlater text\n"),
    _marker(f"{_line()}\n\n"),
    _marker(f" {_line()}\n"),
    _marker(f"{_line()}\n", code=2),
    _marker(f"{_line()}\n", error="execution timed out at 9 seconds"),
    _marker(f"{_line(exit=0, upload_exit=0)}\n"),
    _marker(f"{_line(exit=0, upload_exit=22)}\n"),
    _marker(f"{_line()}\n", trigger_id="another.run.0"),
    _marker(f"{_line(stage='other')}\n"),
    _marker(f"{_line(exit=True)}\n"),
    _marker(f"{_line(exit=-9)}\n", code=-9),
    _marker(f"{_line(upload_exit=None)}\n"),
    _marker(f"{_line(cut=1)}\n"),
    _marker(f"{_line(extra=1)}\n"),
    _marker(_line().replace("openci", "\\u006fpenci") + "\n"),
    _marker(_line().replace(":", ": ") + "\n"),
    _marker("[" * 100_000 + "\n"),
], ids=range(21))
def test_anything_else_is_no_record(marker):
    assert read_operation_outcome(marker, _ID) is None


@pytest.mark.parametrize(("changes", "succeeded"), [
    ({"stage": "apply", "exit": 0, "command_exit": 0, "upload_exit": 22}, True),
    ({"stage": "plan upload", "exit": 22, "command_exit": 0}, True),
    ({"stage": "saving output", "exit": 1, "command_exit": 0}, True),
    ({"stage": "saving output", "exit": 1, "command_exit": None}, False),
    ({"stage": "apply", "exit": 22, "command_exit": 22, "upload_exit": 22}, False),
    ({"stage": "pinned plan download", "exit": 22, "command_exit": None}, False),
    ({"stage": "plan checks", "exit": 1, "command_exit": 0}, False),
    ({"stage": "scan", "exit": 1, "command_exit": 0, "upload_exit": 22}, False),
])
def test_only_a_lost_upload_or_file_leaves_a_command_success(changes, succeeded):
    assert OperationOutcome(**{**_FIELDS, **changes}).command_succeeded is succeeded


def test_upload_problems_are_not_quoted_after_a_failed_command():
    output = f"invalid\n\n{SAVING_FILES}\nError: upload failed for init.out (exit 22)\n"
    assert quotable_output(output) == "invalid\n\n"
    result = parse_result(_marker(output), _ID)
    assert (result.error, result.credential_expired) == ("step failed with exit code 1", False)


@pytest.mark.parametrize("output", [
    f"invalid\n{SAVING_FILES}\n<Error><Code>ExpiredToken</Code></Error>\n",
    f"ExpiredToken: old\n{OUTPUT_CUT}\n",
])
def test_text_that_is_not_quoted_still_says_that_a_credential_expired(output):
    result = parse_result(_marker(output), _ID)
    assert (result.error, result.credential_expired) == ("step failed with exit code 1", True)


def _limit(data: bytes, budget: int) -> tuple[bytes, int]:
    done = subprocess.run(
        [sys.executable, "-I", "-c", OUTPUT_LIMITER, str(budget)], input=data, capture_output=True, check=False
    )
    assert not done.stderr
    return done.stdout, done.returncode


@pytest.mark.parametrize(("data", "printed"), [
    (b"", b""),
    (b"one\ntwo\n", b"one\ntwo\n"),
    (b"one\ntwo", b"one\ntwo\n"),
    (b"\xff\xfe\n", b"\xff\xfe\n"),
])
def test_output_under_the_limit_is_copied(data, printed):
    assert _limit(data, 100) == (printed, 0)


@pytest.mark.parametrize("data", [
    b"first\n" + b"x" * 200 + b"\nlast\n",
    b"first\n" + b"x" * 300_000,
    b"first\n" + "\u4e2d".encode() * 20 + b"\nlast\n",
    b"first\n" + b"\x01" * 20 + b"\nlast\n",
])
def test_output_over_the_limit_stops_after_a_whole_line(data):
    """The limit counts the size in the marker, where one character can take twelve bytes."""
    assert _limit(data, 100) == (f"first\n\n{OUTPUT_CUT}\n".encode(), 3)
