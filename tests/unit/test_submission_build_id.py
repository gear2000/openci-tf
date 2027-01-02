# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The build that runs an accepted apply or destroy stays on its submission row."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from src.platform.aws import run_registry
from src.services.run_folder import publish_mutation_progress
from tests.unit.test_dispatch_acceptance_boundary import _BUILD, _Dispatch
from tests.unit.test_stopped_mutation_links import _Run

_OTHER_BUILD = "worker:99999999-2222-3333-4444-555555555555"


class _Table:
    """Submission rows that follow the written condition and update, as DynamoDB does."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    @property
    def row(self) -> dict[str, Any]:
        [row] = self.rows.values()
        return row

    def get_item(self, *, Key: dict[str, str], **_: Any) -> dict[str, Any]:
        return {"Item": self.rows[Key["sk"]]} if Key["sk"] in self.rows else {}

    def put_item(self, *, Item: dict[str, Any], **_: Any) -> None:
        self.rows[Item["sk"]] = Item

    def update_item(
        self,
        *,
        Key: dict[str, str],
        UpdateExpression: str,
        ConditionExpression: str,
        ExpressionAttributeNames: dict[str, str],
        ExpressionAttributeValues: dict[str, Any],
    ) -> None:
        row = self.rows.get(Key["sk"], {})

        def holds(test: str) -> bool:
            if test.startswith("attribute_exists("):
                return test.removeprefix("attribute_exists(").removesuffix(")") in row
            if test.startswith("attribute_not_exists("):
                return test.removeprefix("attribute_not_exists(").removesuffix(")") not in row
            name, value = test.split(" = ")
            return row.get(ExpressionAttributeNames.get(name, name)) == ExpressionAttributeValues[value]

        for part in ConditionExpression.split(" AND "):
            group = part[1:-1] if part.startswith("(") else part
            if not any(holds(test) for test in group.split(" OR ")):
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        for change in UpdateExpression.removeprefix("SET ").split(", "):
            name, value = change.split(" = ")
            row[name] = ExpressionAttributeValues[value]


def _start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, action: str, target: str
) -> tuple[_Dispatch, _Table]:
    dispatch, table = _Dispatch(monkeypatch, tmp_path, mode, action, target), _Table()
    monkeypatch.setattr(run_registry._shared, "_table", lambda: table)
    return dispatch, table


@pytest.fixture(params=["apply", "destroy"])
def sent(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[_Dispatch, _Table]:
    return _start(monkeypatch, tmp_path, "standalone", request.param, "codebuild")


def _comment(monkeypatch: pytest.MonkeyPatch, **behaviour: Any) -> None:
    monkeypatch.setattr(publish_mutation_progress, "publish_mutation_progress", Mock(**behaviour))


def test_found_build_is_saved_with_the_notification(sent: tuple[_Dispatch, _Table]) -> None:
    dispatch, table = sent
    result = dispatch.run()
    assert table.row["codebuild_build_id"] == result["codebuild_build_id"] == _BUILD
    assert (table.row["status"], table.row["notification_status"]) == ("accepted", "succeeded")


def test_found_build_is_saved_when_the_comment_fails(
    sent: tuple[_Dispatch, _Table], monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch, table = sent
    _comment(monkeypatch, side_effect=RuntimeError("no comment"))
    result = dispatch.run()
    assert table.row["codebuild_build_id"] == result["codebuild_build_id"] == _BUILD
    # The build does not hide that the comment failed.
    assert result["notification_status"] == table.row["notification_status"] == "failed"
    assert table.row["notification_failed"] is True
    assert table.row["notification_error"] == "no comment"


def test_found_build_is_saved_when_no_comment_was_due(
    sent: tuple[_Dispatch, _Table], monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch, table = sent
    _comment(monkeypatch, return_value={"updated": False, "reason": "not a pull request"})
    dispatch.run()
    assert (table.row["codebuild_build_id"], table.row["notification_status"]) == (_BUILD, "skipped")


def test_build_of_another_job_is_not_saved(
    sent: tuple[_Dispatch, _Table], monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch, table = sent
    monkeypatch.setattr("src.platform.aws.engine.time.sleep", lambda _seconds: None)
    dispatch.build_trigger = "another-trigger"
    dispatch.run()
    assert "codebuild_build_id" not in table.row
    assert table.row["notification_status"] == "skipped"


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_lambda_job_has_no_lookup_and_no_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str
) -> None:
    dispatch, table = _start(monkeypatch, tmp_path, "config0-addon", action, "lambda")
    result = dispatch.run()
    assert dispatch.lookups == 0
    assert "codebuild_build_id" not in result and "codebuild_build_id" not in table.row
    assert (table.row["execution_target"], table.row["notification_status"]) == ("lambda", "succeeded")


def test_a_repeated_write_keeps_the_same_build_and_refuses_another(
    sent: tuple[_Dispatch, _Table],
) -> None:
    dispatch, table = sent
    dispatch.run()
    write = {
        "run_id": table.row["run_id"], "folder": table.row["folder"], "attempt": 0,
        "execution_id": dispatch.trigger_id, "notification_status": "skipped", "execution_target": "codebuild",
    }
    run_registry.record_folder_submission_notification(**write, codebuild_build_id=_BUILD)
    run_registry.record_folder_submission_notification(**write)
    assert (table.row["codebuild_build_id"], table.row["notification_status"]) == (_BUILD, "skipped")
    before = dict(table.row)
    for wrong in ({"codebuild_build_id": _OTHER_BUILD}, {"codebuild_build_id": _BUILD, "execution_id": "other"}):
        with pytest.raises(ClientError, match="ConditionalCheckFailed"):
            run_registry.record_folder_submission_notification(**{**write, **wrong})
    assert table.row == before


def test_a_refused_build_never_loses_the_accepted_job(
    sent: tuple[_Dispatch, _Table], monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch, table = sent

    def another_writer(**_: Any) -> dict[str, Any]:
        table.row["codebuild_build_id"] = _OTHER_BUILD
        return {"updated": True}

    _comment(monkeypatch, side_effect=another_writer)
    assert dispatch.run()["submission_status"] == "accepted"
    assert (table.row["status"], table.row["codebuild_build_id"]) == ("accepted", _OTHER_BUILD)


def test_stopped_run_links_the_saved_build_without_a_search(
    sent: tuple[_Dispatch, _Table], monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch, table = sent
    _comment(monkeypatch, side_effect=RuntimeError("no comment"))
    dispatch.run()
    stopped = _Run(monkeypatch)
    stopped.submissions["infra/vpc", 0] = table.row
    body = stopped.stop(dispatch.action)
    assert f"/build/{_BUILD}/" in body
    assert stopped.lookups == []
