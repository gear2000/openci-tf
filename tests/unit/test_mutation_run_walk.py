# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Walk whole apply and destroy runs. Check the console, rows, locks, comment and step credit together."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers.asl_reachability import render_mutation_outer_definition
from tests.helpers.mutation_walk import MutationRun
from tests.helpers.read_outer_walk import RUN_ID

_FOLDERS = ["infra/vpc", "infra/rds", "infra/app"]
_STEP = {
    "repo_name": "org/repo", "commit_hash": "a" * 40, "trigger_id": "trigger", "pr_number": 1, "pipeline": "core",
    "pipeline_step_index": 2, "pipeline_step_count": 3, "pipeline_sha256": "b" * 64,
}


@pytest.fixture(scope="module", params=["apply", "destroy"])
def graph(request: pytest.FixtureRequest) -> tuple[str, dict[str, Any]]:
    return request.param, render_mutation_outer_definition(f"openci_tf_{request.param}")


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MutationRun:
    return MutationRun(monkeypatch, tmp_path, _FOLDERS)


def _start(run: MutationRun, graph: tuple[str, dict[str, Any]], **event: Any) -> str:
    action, definition = graph
    return run.start(definition, action=action, **{"folders": _FOLDERS, **event})


def _start_step(run: MutationRun, graph: tuple[str, dict[str, Any]], folder: str = "infra/rds") -> str:
    """Start one step of a pipeline. A step has one folder."""
    return _start(run, graph, folders=[folder], webhook_info=dict(_STEP))


def _statuses(run: MutationRun) -> dict[str, Any]:
    return {folder: row["status"] for folder, row in run.rows.items()}


def _cause(run: MutationRun) -> str:
    assert run.ending is not None
    return run.ending.cause


def test_every_folder_succeeds(graph: Any, run: MutationRun) -> None:
    assert _start(run, graph) == "Done", run.caught

    assert run.started == _FOLDERS
    assert run.ending is None
    assert _statuses(run) == {folder: "succeeded" for folder in _FOLDERS}
    assert run.run["status"] == "succeeded"
    assert run.locks == {}
    assert len(run.github.updated) >= 1


def test_a_confirmed_second_attempt_lets_the_next_folder_start(graph: Any, run: MutationRun) -> None:
    run.endings["infra/rds"] = "retried"

    assert _start(run, graph) == "Done", run.caught

    assert run.started == _FOLDERS
    assert run.rows["infra/rds"]["attempt"] == 1
    # The first attempt owned the lock, and it is free as well.
    assert run.locks == {}


@pytest.mark.parametrize(
    ("ending", "row", "sentence"),
    [
        ("failed", "failed", "Folder 'infra/rds' failed."),
        ("lost", "unknown", "The result of folder 'infra/rds' is unknown."),
        ("unsaved", "unknown", "The result of folder 'infra/rds' is unknown."),
        ("overtaken", "unknown", "The result of folder 'infra/rds' is unknown."),
    ],
)
def test_the_first_folder_without_a_confirmed_success_stops_the_rest(
    graph: Any, run: MutationRun, ending: str, row: str, sentence: str
) -> None:
    run.endings["infra/rds"] = ending

    assert _start(run, graph) == "RunFailed"

    assert run.started == ["infra/vpc", "infra/rds"]
    assert _statuses(run) == {"infra/vpc": "succeeded", "infra/rds": row}
    assert _cause(run).startswith(sentence)
    assert run.run["status"] == "failed"
    assert run.locks == {}


def test_a_broken_check_after_a_saved_success_stops_and_keeps_the_success(graph: Any, run: MutationRun) -> None:
    child = run._child

    def break_check(item: dict[str, Any]) -> dict[str, Any]:
        if item["folder"] == "infra/rds":
            run.broken_states.add("KeepFolderResult")
        return child(item)

    run._child = break_check  # type: ignore[method-assign]

    assert _start(run, graph) == "RunFailed"

    assert run.started == ["infra/vpc", "infra/rds"]
    assert _statuses(run) == {"infra/vpc": "succeeded", "infra/rds": "succeeded"}
    assert _cause(run) == "Stopped at folder infra/rds: its result could not be checked."
    assert run.locks == {}


@pytest.mark.parametrize("lost", ["bundle", "pointer"])
@pytest.mark.parametrize("ending", ["ok", "failed"])
def test_a_lost_save_reply_keeps_the_real_outcome(graph: Any, run: MutationRun, lost: str, ending: str) -> None:
    run.endings["infra/app"] = ending
    run.lost_save_reply = lost

    last = _start(run, graph)

    assert "RecoverSavedResult" in run.path
    assert "CloseRunAndUnlock" not in run.path
    assert run.started == _FOLDERS
    assert last == ("Done" if ending == "ok" else "RunFailed")
    assert run.run["status"] == ("succeeded" if ending == "ok" else "failed")
    assert run.locks == {}
    assert run._publication_pending[RUN_ID]["delivered_at"]


@pytest.mark.parametrize("lost", ["no bundle", "no pointer"])
def test_a_result_that_cannot_be_saved_is_told(graph: Any, run: MutationRun, lost: str) -> None:
    run.lost_save_reply = lost

    assert _start(run, graph) == "ResultUnavailable"

    assert _cause(run) == "Every folder succeeded. The result of this run could not be saved."
    assert ("WarnResultNotSaved" in run.path) is (lost == "no bundle")
    # The saved rows still say what each folder did.
    assert _statuses(run) == {folder: "succeeded" for folder in _FOLDERS}
    assert run.run["status"] == "failed"
    assert run.locks == {}


@pytest.mark.parametrize("ending", ["ok", "failed"])
def test_a_delivery_that_does_not_start_is_told_apart_from_the_work(
    graph: Any, run: MutationRun, ending: str
) -> None:
    run.endings["infra/app"] = ending
    run.broken_states.add("StartCommentDelivery")

    assert _start(run, graph) == "DeliveryStartFailed"

    assert _cause(run).startswith("Every folder succeeded." if ending == "ok" else "Folder 'infra/app' failed.")
    assert _cause(run).endswith("The delivery of its comment was not confirmed to start.")
    assert run.run["status"] == ("succeeded" if ending == "ok" else "failed")
    assert run.locks == {}


@pytest.mark.parametrize(
    ("approval", "last"),
    [({"intent_failed": True}, "ApprovalRefused"), ({}, "RunFailed"), ({"intent_confirmed": False}, "RunFailed")],
)
def test_no_folder_starts_without_an_affirmed_approval(
    graph: Any, run: MutationRun, approval: dict[str, Any], last: str
) -> None:
    run.approval = approval

    assert _start(run, graph) == last

    assert run.started == []
    assert run.rows == {}
    assert run.locks == {}


def test_a_folder_held_by_another_run_stops_before_any_folder(graph: Any, run: MutationRun) -> None:
    other = "1787660000000.00000000.aaaaaaaaaaaa.0"
    run.locks["infra/rds"] = other

    assert _start(run, graph) == "RunFailed"

    assert run.started == []
    assert _cause(run) == "The folders could not be resolved and locked. No folder was started."
    assert run.locks == {"infra/rds": other}


def test_a_run_without_a_pull_request_closes_in_the_registry(graph: Any, run: MutationRun) -> None:
    run.endings["infra/rds"] = "lost"

    assert _start(run, graph, notification_target={"type": "registry"}) == "RunFailed"

    assert "StartCommentDelivery" not in run.path
    assert _statuses(run) == {"infra/vpc": "succeeded", "infra/rds": "unknown"}
    assert run.run["status"] == "failed"
    assert run.locks == {}


@pytest.mark.parametrize("ending", ["ok", "retried"])
def test_a_delivered_step_lets_the_next_step_start(graph: Any, run: MutationRun, ending: str) -> None:
    run.endings["infra/rds"] = ending

    assert _start_step(run, graph) == "Done", run.caught

    assert run.credits == [2]
    assert run._publication_pending[RUN_ID]["checkpoint_granted_at"]


@pytest.mark.parametrize("lost", ["bundle", "pointer"])
def test_a_lost_reply_still_gives_the_step_its_credit_once(graph: Any, run: MutationRun, lost: str) -> None:
    run.lost_save_reply = lost

    assert _start_step(run, graph) == "Done", run.caught

    assert run.started == ["infra/rds"]
    assert run.credits == [2]


def test_a_delivery_that_lost_its_last_reply_gives_the_credit_when_it_runs_again(graph: Any, run: MutationRun) -> None:
    run.lost_save_reply = "delivered"
    assert _start_step(run, graph) == "Done", run.caught
    assert run.credits == []
    comments = dict(run.github.comments)

    run.deliver([])

    assert run.credits == [2]
    assert run.github.comments == comments


@pytest.mark.parametrize("ending", ["failed", "lost", "unsaved", "overtaken"])
def test_an_unconfirmed_step_earns_no_credit(graph: Any, run: MutationRun, ending: str) -> None:
    run.endings["infra/rds"] = ending

    assert _start_step(run, graph) == "RunFailed"

    assert run.credits == []


def test_a_step_that_could_not_be_saved_earns_no_credit(graph: Any, run: MutationRun) -> None:
    run.lost_save_reply = "no bundle"

    assert _start_step(run, graph) == "ResultUnavailable"

    assert run.credits == []


def test_a_refused_step_credit_fails_the_delivery_and_not_the_work(graph: Any, run: MutationRun) -> None:
    run.credit_refused = True

    assert _start_step(run, graph) == "Done"

    assert run.run["status"] == "succeeded"
    assert any("step credit was refused" in error for error in run.caught)
    assert "checkpoint_granted_at" not in run._publication_pending[RUN_ID]
