# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A returned folder record counts only when the saved evidence of that attempt agrees with it."""

from __future__ import annotations

from typing import Any

import pytest

from src.domain.engine.execution_id import compose_execution_id
from src.domain.engine.summary import build_keep_folder_map_outcome

RUN = "1787000000000.abc12345"
FOLDER = "infra/b"
ACCOUNT = "123456789012"
DIGEST = "a" * 64
IDS = [compose_execution_id(RUN, FOLDER, attempt) for attempt in range(3)]


class Evidence:
    """The registry rows and the manifests of one folder."""

    def __init__(self) -> None:
        self.submissions: dict[int, dict[str, Any]] = {}
        self.attempts: dict[int, dict[str, Any]] = {}
        self.manifests: dict[str, dict[str, Any]] = {}

    def sent(self, attempt: int) -> None:
        self.submissions[attempt] = {"execution_id": IDS[attempt], "status": "accepted", "attempt": attempt}

    def saved(self, attempt: int = 0, status: str = "succeeded") -> None:
        self.sent(attempt)
        uri = f"s3://tmp/{attempt}/manifest.json"
        self.attempts[attempt] = {
            "execution_id": IDS[attempt],
            "account_id": ACCOUNT,
            "status": status,
            "manifest_sha256": DIGEST,
            "manifest_s3_uri": uri,
        }
        self.manifests[uri] = {
            "manifest_sha256": DIGEST,
            "execution_id": IDS[attempt],
            "run_id": RUN,
            "repo_name": "org/repo",
            "commit_hash": "c" * 40,
            "account_id": ACCOUNT,
            "folder": FOLDER,
            "action": "apply",
            "attempt": attempt,
            "source_plan_run_id": "plan-run",
        }

    def convert(self, output: Any, *, action: str = "apply", **item: Any) -> dict[str, Any]:
        state = {
            "run_id": RUN,
            "folder": FOLDER,
            "account_id": ACCOUNT,
            "action": action,
            "attempt": 0,
            "execution_id": IDS[0],
            "repo_name": "org/repo",
            "commit_hash": "c" * 40,
            "source_plan_run_id": "plan-run",
            "step_index": 0,
            "child_execution": {"Output": output},
            **item,
        }
        return build_keep_folder_map_outcome(
            state,
            submission_lookup=lambda _run, _folder, attempt: self.submissions.get(attempt),
            attempt_lookup=lambda _run, _folder, attempt: self.attempts.get(attempt),
            manifest_lookup=self.manifests.get,
        )


def _success(attempt: int = 0, **changes: Any) -> dict[str, Any]:
    return {"exec_id": IDS[attempt], "attempt": attempt, "succeeded": True, "manifest_sha256": DIGEST, **changes}


def _assert_stopped(outcome: dict[str, Any], reason: str) -> None:
    assert outcome["status"] == "infrastructure_error"
    assert outcome["succeeded"] is False
    assert outcome["stop_reason"] == reason
    # The item keeps its own identity, whatever the record claimed.
    assert outcome["execution_id"] == IDS[0]
    assert "output" not in outcome


@pytest.mark.parametrize("attempt", [0, 1])
def test_a_committed_apply_counts_for_the_attempt_that_ran(attempt: int) -> None:
    evidence = Evidence()
    if attempt:
        evidence.saved(0, "failed")
    evidence.saved(attempt)

    outcome = evidence.convert(_success(attempt))

    assert outcome["output"]["succeeded"] is True
    assert outcome["execution_id"] == outcome["output"]["exec_id"] == IDS[attempt]
    assert "stop_reason" not in outcome


@pytest.mark.parametrize("status", ["failed", "unknown", "running"])
def test_a_success_that_the_registry_does_not_confirm_stops(status: str) -> None:
    evidence = Evidence()
    evidence.saved(0, status)
    _assert_stopped(evidence.convert(_success()), "no saved success for this attempt")


def test_an_accepted_apply_without_a_saved_result_stops() -> None:
    evidence = Evidence()
    evidence.sent(0)
    _assert_stopped(evidence.convert(_success()), "no saved success for this attempt")


def test_a_newer_accepted_attempt_overrides_an_older_success() -> None:
    evidence = Evidence()
    evidence.saved(0)
    evidence.sent(1)
    _assert_stopped(evidence.convert(_success()), "a newer attempt has no confirmed result")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("action", "destroy"),
        ("account_id", "999999999999"),
        ("folder", "infra/c"),
        ("run_id", "other-run"),
        ("commit_hash", "d" * 40),
        ("source_plan_run_id", "another-plan"),
        ("attempt", 1),
        ("manifest_sha256", "b" * 64),
    ],
)
def test_a_manifest_of_another_change_stops(field: str, value: Any) -> None:
    evidence = Evidence()
    evidence.saved(0)
    evidence.manifests["s3://tmp/0/manifest.json"][field] = value
    _assert_stopped(evidence.convert(_success()), "saved evidence does not match this run")


def test_a_missing_manifest_stops() -> None:
    evidence = Evidence()
    evidence.saved(0)
    evidence.manifests.clear()
    _assert_stopped(evidence.convert(_success()), "saved evidence does not match this run")


@pytest.mark.parametrize("action", ["apply", "plan"])
@pytest.mark.parametrize("succeeded", [True, False])
@pytest.mark.parametrize("exec_id", ["", None, "other.folder.0", IDS[2]])
def test_a_foreign_identity_never_travels_on(action: str, succeeded: bool, exec_id: Any) -> None:
    evidence = Evidence()
    evidence.saved(0)
    outcome = evidence.convert(_success(exec_id=exec_id, succeeded=succeeded), action=action)
    assert outcome["status"] == "infrastructure_error"
    assert outcome["execution_id"] == IDS[0]
    assert outcome["error"] == "child execution identity mismatch"
    assert "output" not in outcome


@pytest.mark.parametrize("action", ["apply", "plan"])
@pytest.mark.parametrize("succeeded", [None, "true", 1])
def test_only_a_real_boolean_is_a_result(action: str, succeeded: Any) -> None:
    evidence = Evidence()
    evidence.saved(0)
    outcome = evidence.convert(_success(succeeded=succeeded), action=action)
    assert outcome["status"] == "infrastructure_error"
    assert outcome["error"] == "malformed child execution output"


def test_a_declared_attempt_must_match_the_execution() -> None:
    evidence = Evidence()
    evidence.saved(0)
    _assert_stopped(evidence.convert({**_success(), "attempt": 1}), "child execution identity mismatch")


def test_a_reported_failure_keeps_its_record_and_stops_with_a_fixed_text() -> None:
    evidence = Evidence()
    evidence.saved(0, "failed")
    outcome = evidence.convert({"exec_id": IDS[0], "attempt": 0, "succeeded": False, "error": "apply failed"})
    assert outcome["output"]["error"] == "apply failed"
    assert outcome["stop_reason"] == "the command did not succeed"


@pytest.mark.parametrize("row", ["unknown", "succeeded", "missing", "of another execution"])
def test_a_reported_failure_that_no_failed_row_confirms_is_unknown(row: str) -> None:
    evidence = Evidence()
    evidence.sent(0)
    if row != "missing":
        evidence.saved(0, "failed" if row == "of another execution" else row)
    if row == "of another execution":
        evidence.attempts[0]["execution_id"] = IDS[1]
    outcome = evidence.convert({"exec_id": IDS[0], "attempt": 0, "succeeded": False, "error": "upload refused"})
    assert outcome["output"] == {"exec_id": IDS[0], "attempt": 0, "succeeded": False, "error": "upload refused"}
    assert outcome["stop_reason"] == "its result is unknown"


def test_a_stopped_child_has_no_record() -> None:
    _assert_stopped(
        Evidence().convert(None, child_execution=None), "the folder run stopped without returning a result"
    )


def test_a_read_result_needs_no_registry_and_carries_no_stop_reason() -> None:
    outcome = Evidence().convert(_success(), action="plan")
    assert outcome["output"]["succeeded"] is True
    assert "stop_reason" not in outcome
    failed = Evidence().convert({"exec_id": IDS[0], "succeeded": False, "error": "plan failed"}, action="plan")
    assert failed["output"]["error"] == "plan failed"
    assert "stop_reason" not in failed
