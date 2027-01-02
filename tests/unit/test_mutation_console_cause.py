# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The console says that a command failed only when the command failed.

The folder result comes from the real script, ProbeDone and Collect. The parent is the rendered graph.
"""
from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.platform.aws import run_registry
from tests.helpers import folder_script_run
from tests.helpers.asl_reachability import render_mutation_outer_definition
from tests.helpers.folder_script_run import FolderRun
from tests.helpers.mutation_walk import MutationRun
from tests.helpers.read_outer_walk import RUN_ID
from tests.unit.test_plan_summary import registry  # noqa: F401

_FOLDERS = ["infra/vpc", "infra/rds", "infra/app"]
_FOLDER = "infra/rds"
_STALE = "echo; echo 'Error: Saved plan is stale'; echo; exit 1"
_UPLOAD_ERROR = "command succeeded, evidence incomplete: artifact upload failed with exit code 22"
_COMMAND_FAILED = "Stopped at folder infra/rds: the command did not succeed."
_RESULT_UNKNOWN = "Stopped at folder infra/rds: its result is unknown."


@pytest.fixture(params=["apply", "destroy"])
def walk(request, tmp_path, monkeypatch, registry):  # noqa: F811
    """Run the folder first, then the parent with the result and the row that the folder left."""
    action = request.param

    def start(command: str, *, refuse_upload: bool, rows_unreadable: bool = False) -> tuple[MutationRun, dict[str, Any]]:
        monkeypatch.setattr(folder_script_run, "RUN_ID", RUN_ID)
        monkeypatch.setattr(folder_script_run, "_FOLDER", _FOLDER)
        (tmp_path / "folder").mkdir()
        deny = f"{action}.out" if refuse_upload else ""
        # A destroy also runs the apply command, on its pinned destroy plan.
        folder = FolderRun(tmp_path / "folder", monkeypatch, action, {"apply": command}, deny=deny)
        summary, _ = folder.run_script().finish()
        attempt = run_registry.get_folder_attempt(RUN_ID, _FOLDER, 0)
        assert attempt is not None

        run = MutationRun(monkeypatch, tmp_path / "clone", _FOLDERS)
        child = run._child

        def real_result(item: dict[str, Any]) -> dict[str, Any]:
            if item["folder"] != _FOLDER:
                return child(item)
            run.started.append(_FOLDER)
            run._send(item, 0)
            run._put_row(**attempt)
            return {"Output": summary}

        def unreadable(*_: Any) -> None:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")

        monkeypatch.setattr(run, "_child", real_result)
        if rows_unreadable:
            monkeypatch.setattr(run_registry, "get_latest_folder_evidence", unreadable)
        last = run.start(render_mutation_outer_definition(f"openci_tf_{action}"), action=action, folders=_FOLDERS)
        assert last == "RunFailed", run.caught
        assert run.started == ["infra/vpc", _FOLDER]
        assert run.run["status"] == "failed"
        assert run.locks == {}
        return run, summary

    return start


def _stops(run: MutationRun) -> list[str]:
    """What the folder loop said when it stopped."""
    return [line for line in run.caught if "Stopped at folder" in line]


def _ending(run: MutationRun) -> str:
    assert run.ending is not None
    return run.ending.cause


def test_a_command_that_only_lost_its_upload_is_not_called_failed(walk):
    run, summary = walk("echo done", refuse_upload=True)

    assert (run.rows[_FOLDER]["status"], summary["error"]) == ("unknown", _UPLOAD_ERROR)
    assert len(_stops(run)) == 1 and _RESULT_UNKNOWN in _stops(run)[0]
    assert _ending(run).startswith("The result of folder 'infra/rds' is unknown.")


@pytest.mark.parametrize("refuse_upload", [False, True])
def test_a_failed_command_stays_failed_and_keeps_its_first_cause(walk, refuse_upload):
    run, summary = walk(_STALE, refuse_upload=refuse_upload)

    assert (run.rows[_FOLDER]["status"], summary["error"]) == ("failed", "Error: Saved plan is stale")
    assert len(_stops(run)) == 1 and _COMMAND_FAILED in _stops(run)[0]
    assert _ending(run).startswith("Folder 'infra/rds' failed.")


@pytest.mark.parametrize(
    ("command", "refuse_upload", "cause"), [("echo done", True, _RESULT_UNKNOWN), (_STALE, False, _COMMAND_FAILED)]
)
def test_the_run_ends_with_what_the_loop_saw_when_the_rows_cannot_be_read(walk, command, refuse_upload, cause):
    run, _ = walk(command, refuse_upload=refuse_upload, rows_unreadable=True)

    assert _ending(run) == cause
