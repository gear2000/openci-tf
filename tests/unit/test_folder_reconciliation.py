# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cleanup of a stopped run keeps recorded results and never invents one for a folder that did not start."""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.domain.engine.execution_id import compose_execution_id
from src.platform.aws.run_registry import folders as registry_folders
from src.services.orchestration import finalize_run

RUN = "1787660208876.7e34ddd6"
ACCOUNT = "123456789012"
FOLDERS = ["infra/a", "infra/b", "infra/c"]


class Registry:
    """The submission and attempt rows of one run, with the locks and the run status."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.submissions: dict[tuple[str, int], dict[str, Any]] = {}
        self.attempts: dict[tuple[str, int], dict[str, Any]] = {}
        self.released: list[str] = []
        self.run_status = "running"
        self.broken = False
        monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
        monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
        monkeypatch.setattr(finalize_run.time, "sleep", lambda _: None)
        monkeypatch.setattr(finalize_run, "dynamo_table", lambda _: object())
        monkeypatch.setattr(finalize_run.run_lock, "release_all", lambda _t, run: self.released.append(run) or 1)
        monkeypatch.setattr(finalize_run, "finalize_run_if_running", self._close)
        monkeypatch.setattr(registry_folders, "get_folder_submission", self._submission)
        for module in (registry_folders, finalize_run):
            monkeypatch.setattr(module, "get_folder_attempt", self._attempt)
            monkeypatch.setattr(module, "put_folder_record", self._put)

    def _read(self) -> None:
        if self.broken:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "GetItem")

    def _submission(self, _run: str, folder: str, attempt: int) -> dict[str, Any] | None:
        self._read()
        return self.submissions.get((folder, attempt))

    def _attempt(self, _run: str, folder: str, attempt: int) -> dict[str, Any] | None:
        self._read()
        return self.attempts.get((folder, attempt))

    def _put(self, **row: Any) -> None:
        self.attempts.setdefault((row["folder"], row["attempt"]), row)

    def _close(self, _run: str, status: str) -> None:
        if self.run_status == "running":
            self.run_status = status

    def sent(self, folder: str, attempt: int = 0) -> None:
        self.submissions[folder, attempt] = {
            "folder": folder,
            "account_id": ACCOUNT,
            "execution_id": compose_execution_id(RUN, folder, attempt),
            "attempt": attempt,
            "status": "accepted",
        }

    def ended(self, folder: str, status: str, attempt: int = 0) -> None:
        self.sent(folder, attempt)
        self.attempts[folder, attempt] = {**self.submissions[folder, attempt], "status": status}

    def statuses(self) -> dict[tuple[str, int], str]:
        return {key: row["status"] for key, row in self.attempts.items()}


def _stopped_event(action: str = "apply") -> dict[str, Any]:
    """The state after a Map failed. AWS drops every partial result, so there are no outcomes."""
    return {
        "run_id": RUN,
        "action": action,
        "folders": FOLDERS,
        "outcomes": [],
        "map_items": [
            {"folder": folder, "account_id": ACCOUNT, "attempt": 0, "e": compose_execution_id(RUN, folder, 0)}
            for folder in FOLDERS
        ],
    }


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
    return Registry(monkeypatch)


def test_ordered_stop_keeps_the_first_result_and_marks_only_the_lost_one_unknown(registry: Registry) -> None:
    registry.ended("infra/a", "succeeded")
    registry.sent("infra/b")

    # The second step of a pipeline. The state counts from zero and the registry from one.
    assert finalize_run.handler({**_stopped_event(), "step_index": 1}, None) == {"finalized": True}

    assert registry.statuses() == {("infra/a", 0): "succeeded", ("infra/b", 0): "unknown"}
    assert registry.attempts["infra/b", 0]["account_id"] == ACCOUNT
    assert registry.attempts["infra/b", 0]["step_index"] == 2
    assert registry.attempts["infra/b", 0]["execution_id"] == compose_execution_id(RUN, "infra/b", 0)
    assert registry.released == [RUN] and registry.run_status == "failed"


def test_a_newer_attempt_without_a_result_is_unknown_although_the_first_attempt_failed(registry: Registry) -> None:
    registry.ended("infra/a", "succeeded")
    registry.ended("infra/b", "failed")
    registry.sent("infra/b", attempt=1)

    finalize_run.handler(_stopped_event(), None)

    assert registry.statuses() == {
        ("infra/a", 0): "succeeded",
        ("infra/b", 0): "failed",
        ("infra/b", 1): "unknown",
    }
    assert registry.attempts["infra/b", 1]["execution_id"] == compose_execution_id(RUN, "infra/b", 1)


def test_parallel_reads_recover_each_folder_on_its_own(registry: Registry) -> None:
    registry.ended("infra/a", "failed")
    registry.sent("infra/c")

    finalize_run.handler(_stopped_event("plan"), None)

    assert registry.statuses() == {("infra/a", 0): "failed", ("infra/c", 0): "unknown"}


def test_cleanup_twice_changes_nothing(registry: Registry) -> None:
    registry.ended("infra/a", "succeeded")
    registry.sent("infra/b")
    finalize_run.handler(_stopped_event(), None)
    first = dict(registry.attempts)

    finalize_run.handler(_stopped_event(), None)
    finalize_run.handler({"detail": {"executionArn": f"arn:aws:states:us-east-1:{ACCOUNT}:execution:x:{RUN}"}}, None)

    assert registry.attempts == first


def test_unreadable_folder_rows_still_release_the_locks_and_close_the_run(registry: Registry) -> None:
    registry.broken = True

    with pytest.raises(RuntimeError):
        finalize_run.handler(_stopped_event(), None)

    assert registry.released == [RUN]
    assert registry.run_status == "failed"
