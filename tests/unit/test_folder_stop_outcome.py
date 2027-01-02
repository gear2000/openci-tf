# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An apply or destroy that the engine has is never called failed without a result that says so."""
from __future__ import annotations

import json
from typing import Any, Callable

import pytest

from src.services.run_folder import collect, poll_done, write_failure_manifest
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO
from tests.helpers.folder_script_run import FolderRun
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition
from tests.helpers.stored_run import ACCOUNT
from tests.unit.test_plan_summary import registry  # noqa: F401
from tests.unit.test_stopped_mutation_links import _RUN, _SOURCE_RUN, _Run
from tests.unit.test_wake_wait import _lookup, _matches

_FOLDER = "infra/vpc"
_EXEC = f"{_RUN}.infra-vpc.0"
_STARTED = "2026-08-18T00:00:00Z"


class _TaskError(Exception):
    """An error that Step Functions names, from the task itself or from Lambda."""

    def __init__(self, name: str, cause: str = "Rate exceeded") -> None:
        super().__init__(cause)
        self.name, self.cause = name, cause


# --- Without an answer about the command ---


def _state(action: str, *, accepted: bool = True, attempt: int = 0, **extra: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "action": action, "run_id": _RUN, "folder": _FOLDER, "attempt": attempt, "repo_name": REPO,
        "commit_hash": HEAD_SHA, "account_id": ACCOUNT, "rules_commit": None, "rules_tree": None,
        "source_plan_run_id": _SOURCE_RUN, "deadline_at": "2000-01-01T00:00:00Z", "step_index": 1, **extra,
    }
    if accepted:
        state["result"] = {
            "exec_id": _EXEC, "attempt": 0, "submitted_at": 1_787_000_000.0,
            "submission_status": "accepted", "execution_target": "codebuild",
        }
    return state


@pytest.fixture
def stopped(monkeypatch: pytest.MonkeyPatch) -> _Run:
    """The renderer of a stopped run, which reads the rows that the real failure writer stores."""
    run = _Run(monkeypatch)
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", lambda _run: {
        "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER},
    })
    monkeypatch.setattr(
        write_failure_manifest, "put_folder_attempt", lambda **row: run.rows.update({(_RUN, row["folder"]): row})
    )
    return run


_WATCH_ERRORS = ["Lambda.TooManyRequestsException", "CredentialExpiredError", "States.Timeout", "ClientError"]


@pytest.mark.parametrize("error", _WATCH_ERRORS)
@pytest.mark.parametrize("looked_before", [False, True])
@pytest.mark.parametrize(("action", "status"), [("apply", "unknown"), ("destroy", "unknown"), ("plan", "failed")])
def test_a_sent_job_that_nobody_could_watch(
    stopped: _Run, error: str, looked_before: bool, action: str, status: str
) -> None:
    state = _state(action, error={"Error": error, "Cause": "Rate exceeded"})
    if looked_before:
        state["probe"] = {"probe_status": "pending", "exec_id": _EXEC, "attempt": 0, "submitted_at": 1_787_000_000.0}
    write_failure_manifest.handler({"event": state, "execution_started_at": _STARTED}, None)
    row = stopped.rows[_RUN, _FOLDER]
    assert (row["status"], row["outcome"]["error"]) == (status, "Rate exceeded")
    assert row["outcome"].get("succeeded") is (False if status == "failed" else None)


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("state", [{"accepted": False}, {"attempt": 1}], ids=["no-answer", "answer-of-another-attempt"])
def test_a_send_that_was_refused_stays_a_failure(stopped: _Run, action: str, state: dict[str, Any]) -> None:
    """The same throttle at the send step means that the engine never got the job."""
    event = _state(action, **state, error={"Error": "Lambda.TooManyRequestsException", "Cause": "Rate exceeded"})
    write_failure_manifest.handler({"event": event, "execution_started_at": _STARTED}, None)
    row = stopped.rows[_RUN, _FOLDER]
    assert (row["status"], row["outcome"]["succeeded"]) == ("failed", False)


# --- From the look at the result to the comment, through the real workflow definition ---


def _follow(action: str, state: dict[str, Any], tasks: dict[str, Callable[[dict[str, Any]], Any]]) -> tuple[list[str], object]:
    """Follow the folder workflow from its look at the result. Return the steps and the shown cause."""
    states, name, path = load_rendered_run_folder_definition(action)["States"], "LookForResult", []
    while True:
        assert len(path) < 10, path
        path.append(name)
        step = states[name]
        if step["Type"] == "Fail":
            present, cause = _lookup(state, step["CausePath"])
            assert present and isinstance(cause, str)
            return path, cause
        if step["Type"] == "Choice":
            name = next((rule["Next"] for rule in step["Choices"] if _matches(rule, state)), step["Default"])
            continue
        given = state
        if "Parameters" in step:
            assert step["Parameters"] == {"event.$": "$", "execution_started_at.$": "$$.Execution.StartTime"}
            given = {"event": state, "execution_started_at": _STARTED}
        try:
            # Step Functions keeps only JSON between two steps.
            answer, field = json.loads(json.dumps(tasks[name](given))), step["ResultPath"]
            name = step["Next"]
        except _TaskError as error:
            catch = next(one for one in step["Catch"] if {error.name, "States.ALL"} & set(one["ErrorEquals"]))
            answer, field, name = {"Error": error.name, "Cause": error.cause}, catch["ResultPath"], catch["Next"]
        state = {**state, field.removeprefix("$."): answer}


def _throttled(_state: dict[str, Any]) -> None:
    raise _TaskError("Lambda.TooManyRequestsException")


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("look", ["expired", "throttled"])
def test_a_lost_result_is_shown_as_unknown_from_the_look_to_the_comment(
    stopped: _Run, monkeypatch: pytest.MonkeyPatch, action: str, look: str
) -> None:
    """An expired answer has an error object where the other answers have text or null."""
    monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", lambda *_: (None, None))
    path, cause = _follow(action, _state(action), {
        "LookForResult": _throttled if look == "throttled" else lambda state: poll_done.handler(state, None),
        "RecordWhyFolderStopped": lambda event: write_failure_manifest.handler(event, None),
    })
    routed = ["WhatHappened"] if look == "expired" else []
    assert path == ["LookForResult", *routed, "RecordWhyFolderStopped", "FolderStopped"]
    reason = f"done marker deadline exceeded for {_EXEC}" if look == "expired" else "Rate exceeded"
    row = stopped.rows[_RUN, _FOLDER]
    assert (cause, row["outcome"]) == (reason, {"status": "unknown", "error": reason})
    assert row["status"] == "unknown"
    body = stopped.stop(action, _FOLDER)
    assert body.startswith(f"## {action.title()} result unknown ❔: `{_FOLDER}`\n")
    assert "may still be running" in body and f"{action.title()} failed" not in body


# --- The command ended and its evidence could not be stored ---


@pytest.fixture
def folder(tmp_path, monkeypatch, registry):  # noqa: F811
    def start(action: str, steps: dict[str, str] | None = None, **options: Any) -> FolderRun:
        return FolderRun(tmp_path, monkeypatch, action, steps or {}, **options).run_script()

    return start


def _stop_saving(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    def stop(**_: Any) -> None:
        raise RuntimeError("storage problem")

    monkeypatch.setattr(collect, step, stop)
    monkeypatch.setattr(collect.time, "sleep", lambda _seconds: None)


_BEFORE_THE_FILES, _BEFORE_THE_ROW = "build_manifest", "put_folder_attempt"


@pytest.mark.parametrize("step", [_BEFORE_THE_FILES, _BEFORE_THE_ROW])
@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("problem", ["upload refused", "upload refused after a printed error", "output not saved"])
def test_a_good_command_is_never_called_a_failed_one(
    folder: Any, monkeypatch: pytest.MonkeyPatch, step: str, action: str, problem: str
) -> None:
    steps, deny = {
        "upload refused": ({}, f"{action}.out"),
        "upload refused after a printed error": ({"apply": "echo 'Error: ignored by the provisioner'; exit 0"}, f"{action}.out"),
        "output not saved": ({"show": f'mkdir "$ARTIFACTS_DIR/{action}.out"; echo shown'}, ""),
    }[problem]
    run = folder(action, steps, deny=deny)
    _stop_saving(monkeypatch, step)
    _, row = run.finish()
    assert run.route == "collect failed"
    assert run.state["probe"]["probe_status"] == "terminal"
    assert row["status"] == "unknown"


def test_a_read_stays_a_failure_when_only_its_upload_was_refused(
    folder: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = folder("plan", deny="validate.out")
    _stop_saving(monkeypatch, _BEFORE_THE_FILES)
    _, row = run.finish()
    assert row["status"] == "failed"
