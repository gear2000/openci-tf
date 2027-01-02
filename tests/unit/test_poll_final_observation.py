# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The last look for the done marker: a result written in time counts, a late one never does."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from botocore.exceptions import ClientError, ConnectionClosedError

from src.core.errors import DoneMarkerTooLargeError, DoneMarkerUnavailableError, MalformedResultError
from src.domain.engine.execution_id import compose_execution_id
from src.platform.aws import engine
from src.services.run_folder import poll_done, write_failure_manifest

_START = 1_700_000_000
_DEADLINE = _START + 600
_RUN = "1787000000000.abc12345"
_EXEC = compose_execution_id(_RUN, "infra/app", 0)
_BUILD = "worker:11111111-2222-3333-4444-555555555555"
_EXPIRED = f"done marker deadline exceeded for {_EXEC}"


def _marker(*, trigger_id: str = _EXEC, succeeded: bool = True) -> dict[str, Any]:
    status = "succeeded" if succeeded else "failed"
    step = {
        "step_name": "step-0", "status": status, "exit_code": 0 if succeeded else 1,
        "duration_seconds": 1.0, "output": "" if succeeded else "Error: sample",
    }
    return {"trigger_id": trigger_id, "status": status, "steps": [step]}


class _Poll:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = float(_START + 30)
        self.stored: object = (None, None)
        self.order: list[str] = []
        for name in ("TMP", "DONE", "PACKAGE"):
            monkeypatch.setenv(f"{name}_BUCKET_NAME", name.lower())
        monkeypatch.setenv("ENGINE_CODEBUILD_PROJECT_NAME", "worker")
        monkeypatch.setattr(poll_done.time, "time", lambda: self.now)
        monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", self._read)
        monkeypatch.setattr(engine, "resolve_codebuild_build_id", self._lookup)

    def _read(self, *_: Any) -> Any:
        self.order.append("marker")
        if isinstance(self.stored, Exception):
            raise self.stored
        return self.stored

    def _lookup(self, *_: Any, **__: Any) -> str:
        self.order.append("build-lookup")
        return _BUILD

    def write(self, at: float, **marker: Any) -> None:
        modified = datetime.fromtimestamp(at, tz=timezone.utc)
        self.stored = (_marker(**marker), {"version_id": "new", "last_modified": modified})

    def state(self, action: str = "apply", *, target: str = "codebuild") -> dict[str, Any]:
        state: dict[str, Any] = {
            "action": action, "run_id": _RUN, "folder": "infra/app", "attempt": 0,
            "repo_name": "org/repo", "commit_hash": "a" * 40, "account_id": "123456789012",
            "rules_commit": None, "rules_tree": None,
            "deadline_at": datetime.fromtimestamp(_DEADLINE, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "result": {
                "exec_id": _EXEC, "attempt": 0, "submitted_at": float(_START),
                "submission_status": "accepted",
            },
        }
        if action in {"apply", "destroy"}:
            state["source_plan_run_id"] = "plan-run"
            state["result"]["execution_target"] = target
        return state

    def look(self, **options: Any) -> dict[str, Any]:
        return poll_done.handler(self.state(**options), None)


@pytest.fixture
def poll(monkeypatch: pytest.MonkeyPatch) -> _Poll:
    return _Poll(monkeypatch)


@pytest.mark.parametrize("seen_late_by", [0, 1, 25])
@pytest.mark.parametrize("succeeded", [True, False])
def test_result_written_in_time_counts_even_when_seen_late(
    poll: _Poll, seen_late_by: int, succeeded: bool
) -> None:
    poll.write(_DEADLINE, succeeded=succeeded)
    poll.now = float(_DEADLINE + seen_late_by)
    answer = poll.look()
    assert answer["probe_status"] == ("complete" if succeeded else "terminal")
    assert answer["succeeded"] is succeeded
    assert poll.order == ["marker"]


@pytest.mark.parametrize("succeeded", [True, False])
@pytest.mark.parametrize("seen_at", [_DEADLINE - 1, _DEADLINE, _DEADLINE + 25])
def test_result_written_late_never_counts(poll: _Poll, seen_at: int, succeeded: bool) -> None:
    poll.write(_DEADLINE + 1, succeeded=succeeded)
    poll.now = float(seen_at)
    answer = poll.look()
    assert answer["probe_status"] == "expired"
    assert answer["failure_reason"] == _EXPIRED
    assert "succeeded" not in answer


_NO_RESULT: list[Any] = [
    pytest.param((None, None), id="absent"),
    pytest.param(
        (_marker(trigger_id="other"), {"version_id": "new", "last_modified": datetime.fromtimestamp(_START + 60, tz=timezone.utc)}),
        id="other-trigger",
    ),
    pytest.param(
        (_marker(), {"version_id": "old", "last_modified": datetime.fromtimestamp(_START - 60, tz=timezone.utc)}),
        id="before-submission",
    ),
    pytest.param(ConnectionClosedError(endpoint_url="https://example.invalid"), id="unreachable"),
    pytest.param(ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject"), id="denied"),
    pytest.param(poll_done.ObjectTooLargeError("too large"), id="too-large"),
    pytest.param(ValueError("malformed JSON object"), id="malformed"),
]


@pytest.mark.parametrize("stored", _NO_RESULT)
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_deadline_without_a_usable_result_is_unknown_for_a_mutation(
    poll: _Poll, stored: object, action: str
) -> None:
    poll.stored = stored
    poll.now = float(_DEADLINE)
    state = poll.state(action)
    state["probe"] = poll_done.handler(state, None)
    assert state["probe"]["probe_status"] == "expired"
    record = write_failure_manifest.build_failure(state, "2026-01-01T00:00:00Z")
    assert record.outcome == {"status": "unknown", "error": _EXPIRED}
    assert poll.order == ["marker"]


def test_deadline_of_a_read_stays_a_failure(poll: _Poll) -> None:
    poll.now = float(_DEADLINE)
    state = poll.state("plan")
    state["probe"] = poll_done.handler(state, None)
    record = write_failure_manifest.build_failure(state, "2026-01-01T00:00:00Z")
    assert record.outcome == {"succeeded": False, "error": _EXPIRED}


@pytest.mark.parametrize(
    ("stored", "raised"),
    [
        (poll_done.ObjectTooLargeError("too large"), DoneMarkerTooLargeError),
        (ValueError("malformed JSON object"), MalformedResultError),
        (ClientError({"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "HeadObject"), DoneMarkerUnavailableError),
    ],
)
def test_unreadable_result_before_the_deadline_is_unknown_for_a_mutation(
    poll: _Poll, stored: Exception, raised: type[Exception]
) -> None:
    poll.stored = stored
    with pytest.raises(raised) as caught:
        poll.look()
    state = {**poll.state(), "error": {"Error": raised.__name__, "Cause": str(caught.value)}}
    assert write_failure_manifest.build_failure(state, None).outcome["status"] == "unknown"


def test_storage_outage_keeps_waiting(poll: _Poll) -> None:
    poll.stored = ClientError(
        {"Error": {"Code": "SlowDown"}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "GetObject"
    )
    answer = poll.look()
    assert (answer["probe_status"], answer["pending_reason"]) == ("pending", "marker_unreachable")


# --- The wait before the last look ---


@pytest.mark.parametrize("poll_seconds", [15, 30, 45])
@pytest.mark.parametrize("left", [45, 31, 30, 16, 15, 7, 1])
def test_no_wait_passes_the_deadline_by_more_than_a_second(
    poll: _Poll, poll_seconds: int, left: int
) -> None:
    poll.now = _DEADLINE - left + 0.4
    state = {**poll.state(), "folder_config": {"poll_seconds": poll_seconds}}
    wait = poll_done.handler(state, None)["poll_seconds"]
    assert type(wait) is int and 1 <= wait <= poll_seconds
    assert poll.now + wait < _DEADLINE + 1


@pytest.mark.parametrize("written", range(_DEADLINE - 50, _DEADLINE + 3))
@pytest.mark.parametrize("poll_seconds", [15, 30, 45])
def test_every_result_in_time_is_found_without_a_wake_up(
    poll: _Poll, written: int, poll_seconds: int
) -> None:
    result = poll.stored
    while True:
        if poll.now >= written:
            poll.write(written)
        else:
            poll.stored = result
        answer = poll_done.handler(
            {**poll.state(), "folder_config": {"poll_seconds": poll_seconds}}, None
        )
        if answer["probe_status"] != "pending":
            break
        poll.now += answer["poll_seconds"]
    assert answer["probe_status"] == ("complete" if written <= _DEADLINE else "expired")
    assert poll.now <= _DEADLINE


# --- The build link of a running folder ---


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("target", ["codebuild", "lambda"])
def test_look_never_waits_for_a_build_lookup(poll: _Poll, target: str, finished: bool) -> None:
    """A slow CodeBuild answer must not end the Lambda that watches an accepted job."""
    if finished:
        poll.write(_START + 20)
    answer = poll.look(target=target)
    assert answer["probe_status"] == ("complete" if finished else "pending")
    assert poll.order == ["marker"]
    assert "codebuild_build_id" not in answer


@pytest.mark.parametrize("finished", [False, True])
def test_known_build_stays_on_the_answer(poll: _Poll, finished: bool) -> None:
    if finished:
        poll.write(_START + 20)
    state = poll.state()
    state["result"]["codebuild_build_id"] = _BUILD
    assert poll_done.handler(state, None)["codebuild_build_id"] == _BUILD
