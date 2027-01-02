# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What an apply or destroy records once the engine may have its job.

Each test sends through the real handler and engine adapters. Only the AWS clients,
the registry table and the clock are replaced.
"""
from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, ConnectionClosedError, ReadTimeoutError
from botocore.response import StreamingBody

from src.core.errors import CredentialExpiredError, DeadlineExceededError, EngineAckError
from src.domain.deadlines import format_deadline
from src.domain.engine.execution_id import compose_execution_id
from src.platform.aws import engine, run_registry
from src.services.run_folder import notify
from src.services.run_folder import prepare_and_submit as prepare
from src.services.run_folder import publish_mutation_progress, write_failure_manifest
from tests.helpers.config0_mutation_dispatch import install_config0_dispatch_table
from tests.unit.test_install_apply_routing import _ApplyHarness, _register_pin

_UNKNOWN = "engine submission outcome unknown"
_BUILD = "worker:11111111-2222-3333-4444-555555555555"
_ROUTES = [
    pytest.param(("standalone", "apply", "codebuild"), id="standalone-apply"),
    pytest.param(("standalone", "destroy", "codebuild"), id="standalone-destroy"),
    pytest.param(("config0-addon", "apply", "lambda"), id="config0-apply-lambda"),
    pytest.param(("config0-addon", "apply", "codebuild"), id="config0-apply-codebuild"),
    pytest.param(("config0-addon", "destroy", "lambda"), id="config0-destroy-lambda"),
    pytest.param(("config0-addon", "destroy", "codebuild"), id="config0-destroy-codebuild"),
]


def _client_error(code: str, operation: str, *, status: int = 400, retries: int = 0) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status, "RetryAttempts": retries},
        },
        operation,
    )


class _Registry:
    """The folder rows that the submit Lambda writes, and the order in which it writes them."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.rows: dict[str, dict[str, Any]] = {}
        self.put_error: Exception | None = None
        self.update_error: Exception | None = None

    def get_item(self, *, Key: dict[str, str], **_: Any) -> dict[str, Any]:
        return {"Item": self.rows[Key["sk"]]} if Key["sk"] in self.rows else {}

    def put_item(self, *, Item: dict[str, Any], **_: Any) -> None:
        self.order.append("accepted-row")
        if self.put_error is not None:
            raise self.put_error
        self.rows[Item["sk"]] = Item

    def update_item(self, *, Key: dict[str, str], ExpressionAttributeValues: dict[str, Any], **_: Any) -> None:
        self.order.append("notification-row")
        if self.update_error is not None:
            raise self.update_error
        self.rows[Key["sk"]]["notification_status"] = ExpressionAttributeValues[":notification_status"]


class _Dispatch:
    """One folder of one install mode, with both engine clients replaced below the adapters."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, action: str, target: str
    ) -> None:
        self.action, self.target = action, target
        self.order: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.failure: object = None
        self.published: list[dict[str, Any]] = []
        self.lookups = 0
        self.builds_visible_after = 0
        self.build_trigger: str | None = None
        self.harness = _ApplyHarness(
            monkeypatch, tmp_path, lane_mode=action, stub_engine_submit=False
        )
        # The harness turns the registry and the notification off. Both belong to this contract.
        monkeypatch.setattr(prepare, "_notify_after_acceptance", notify._notify_after_acceptance)
        monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
        monkeypatch.setenv("ENGINE_CODEBUILD_PROJECT_NAME", "worker")
        self.registry = _Registry(self.order)
        monkeypatch.setattr(run_registry._shared, "_table", lambda: self.registry)
        self.event = self.harness.event(action=action)
        if mode == "standalone":
            monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
        else:
            monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", mode)
            monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
            _register_pin(install_config0_dispatch_table(monkeypatch), self.event, target)
        self.trigger_id = compose_execution_id("apply-run", "infra/app", 0)
        self.lambda_client = Mock()
        self.lambda_client.invoke.side_effect = lambda **request: self._send(request["Payload"])
        self.sfn_client = Mock()
        self.sfn_client.start_execution.side_effect = lambda **request: self._send(request["input"])
        codebuild = Mock()
        codebuild.list_builds_for_project.side_effect = self._list_builds
        codebuild.batch_get_builds.side_effect = self._get_builds
        monkeypatch.setattr(engine, "_lambda_client", lambda: self.lambda_client)
        monkeypatch.setattr(engine, "_stepfunctions_client", lambda: self.sfn_client)
        monkeypatch.setattr(engine, "_codebuild_client", lambda: codebuild)

        def publish(**request: Any) -> dict[str, Any]:
            self.order.append("progress")
            self.published.append(request)
            return {"updated": True}

        monkeypatch.setattr(publish_mutation_progress, "publish_mutation_progress", publish)

    def _send(self, body: str | bytes) -> object:
        self.order.append("send")
        self.sent.append(json.loads(body))
        if isinstance(self.failure, Exception):
            raise self.failure
        if isinstance(self.failure, dict):
            return {**self.failure, "Payload": io.BytesIO(self.failure["Payload"])}
        if self.target == "lambda":
            ack = {"status": "ok", "trigger_id": self.trigger_id}
            return {"Payload": io.BytesIO(json.dumps(ack).encode())}
        return {"executionArn": "arn:engine:execution"}

    def _list_builds(self, **_: Any) -> dict[str, Any]:
        self.order.append("build-lookup")
        self.lookups += 1
        return {"ids": [_BUILD] if self.lookups > self.builds_visible_after else []}

    def _get_builds(self, **_: Any) -> dict[str, Any]:
        value = self.build_trigger or self.trigger_id
        return {"builds": [{"id": _BUILD, "environment": {
            "environmentVariables": [{"name": "TRIGGER_ID", "value": value}]}}]}

    def run(self) -> dict[str, Any]:
        return prepare.handler(self.event, None)

    def recorded_after(self, error: Exception) -> write_failure_manifest.FailureRecord:
        """What the failure writer records when Step Functions catches this error."""
        cause = {"errorMessage": str(error), "errorType": type(error).__name__}
        state = {
            **self.event,
            "source_plan_run_id": "plan-run",
            "error": {"Error": type(error).__name__, "Cause": json.dumps(cause)},
        }
        return write_failure_manifest.build_failure(state, "2026-01-01T00:00:00Z")


@pytest.fixture(params=_ROUTES)
def route(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> _Dispatch:
    return _Dispatch(monkeypatch, tmp_path, *request.param)


@pytest.fixture
def codebuild(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Dispatch:
    return _Dispatch(monkeypatch, tmp_path, "standalone", "apply", "codebuild")


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = float(int(time.time()))
        self.slept: list[float] = []
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(time, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    return _Clock(monkeypatch)


def test_each_route_sends_once_and_saves_acceptance_before_anything_else(route: _Dispatch) -> None:
    result = route.run()

    lookup = ["build-lookup"] if route.target == "codebuild" else []
    assert route.order == ["send", "accepted-row", *lookup, "progress", "notification-row"]
    assert route.sent[0]["trigger_id"] == result["exec_id"] == route.trigger_id
    assert route.sent[0]["execution_target"] == result["execution_target"] == route.target
    used, unused = route.sfn_client.start_execution, route.lambda_client.invoke
    if route.target == "lambda":
        used, unused = unused, used
    used.assert_called_once()
    unused.assert_not_called()
    [row] = route.registry.rows.values()
    assert row["status"] == "accepted" and row["execution_id"] == route.trigger_id
    assert row["execution_target"] == route.target
    assert row["notification_status"] == "succeeded"


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(ConnectionClosedError(endpoint_url="https://example.invalid"), id="closed"),
        pytest.param(ReadTimeoutError(endpoint_url="https://example.invalid"), id="timeout"),
        pytest.param(_client_error("InternalError", "Invoke", status=500), id="500"),
        pytest.param(_client_error("ServiceUnavailable", "StartExecution", status=503), id="503"),
        pytest.param(_client_error("ThrottlingException", "StartExecution", retries=4), id="resent"),
        pytest.param(_client_error("ExecutionAlreadyExists", "StartExecution"), id="exists"),
        pytest.param({"FunctionError": "Unhandled", "Payload": b"{}"}, id="handler-error"),
        pytest.param({"Payload": b"broken"}, id="malformed"),
        pytest.param({"Payload": b'{"status":"ok","trigger_id":"other"}'}, id="other-trigger"),
    ],
)
def test_uncertain_answer_is_sent_once_and_recorded_as_unknown(
    route: _Dispatch, failure: object
) -> None:
    """For CodeBuild a response without an execution ARN is the malformed acknowledgement."""
    route.failure = failure
    with pytest.raises(EngineAckError) as caught:
        route.run()
    assert str(caught.value) == _UNKNOWN
    assert route.order == ["send"]
    record = route.recorded_after(caught.value)
    assert record.outcome == {"status": "unknown", "error": _UNKNOWN}
    assert record.exec_id == route.trigger_id


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_acknowledgement_cut_off_on_the_way_is_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str
) -> None:
    dispatch = _Dispatch(monkeypatch, tmp_path, "config0-addon", action, "lambda")
    body = b'{"status":"ok"'
    cut_off = StreamingBody(io.BytesIO(body), content_length=len(body) + 40)
    dispatch.lambda_client.invoke.side_effect = None
    dispatch.lambda_client.invoke.return_value = {"Payload": cut_off}
    with pytest.raises(EngineAckError) as caught:
        dispatch.run()
    dispatch.lambda_client.invoke.assert_called_once()
    assert dispatch.recorded_after(caught.value).outcome["status"] == "unknown"


def test_clear_refusal_is_a_failure_and_not_a_lost_result(route: _Dispatch) -> None:
    operation = "Invoke" if route.target == "lambda" else "StartExecution"
    route.failure = _client_error("AccessDeniedException", operation, status=403)
    with pytest.raises(ClientError) as caught:
        route.run()
    assert route.order == ["send"]
    assert route.recorded_after(caught.value).outcome["succeeded"] is False


@pytest.mark.parametrize("code", ["ProvisionedThroughputExceededException", "ExpiredTokenException"])
def test_lost_acceptance_row_never_looks_like_a_failed_or_unsent_job(route: _Dispatch, code: str) -> None:
    route.registry.put_error = _client_error(code, "PutItem")
    with pytest.raises(EngineAckError) as caught:
        route.run()
    assert route.order == ["send", "accepted-row"]
    assert not isinstance(caught.value, CredentialExpiredError)
    assert route.recorded_after(caught.value).outcome["status"] == "unknown"


@pytest.mark.parametrize("error_type", ["Sandbox.Timedout", "Lambda.Unknown", "Runtime.ExitError", "Lambda.ServiceException"])
@pytest.mark.parametrize(("action", "outcome"), [("apply", "unknown"), ("destroy", "unknown"), ("plan", None)])
def test_step_that_died_says_nothing_about_the_job(
    codebuild: _Dispatch, error_type: str, action: str, outcome: str | None
) -> None:
    cause = json.dumps({"errorType": error_type, "errorMessage": "Task timed out after 30.00 seconds"})
    state = {
        **codebuild.event, "action": action, "source_plan_run_id": "plan-run",
        "error": {"Error": error_type, "Cause": cause},
    }
    record = write_failure_manifest.build_failure(state, "2026-01-01T00:00:00Z")
    assert record.outcome.get("status") == outcome
    assert record.outcome.get("succeeded") is not True


def test_lost_notification_row_keeps_the_accepted_result(route: _Dispatch) -> None:
    route.registry.update_error = _client_error("InternalServerError", "UpdateItem", status=500)
    result = route.run()
    assert result["submission_status"] == "accepted"
    assert result["exec_id"] == route.trigger_id
    assert route.order.count("send") == 1


def test_failed_progress_and_lost_notification_row_keep_the_accepted_result(
    route: _Dispatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    route.registry.update_error = _client_error("InternalServerError", "UpdateItem", status=500)
    monkeypatch.setattr(
        publish_mutation_progress, "publish_mutation_progress", Mock(side_effect=RuntimeError("no comment"))
    )
    result = route.run()
    assert result["submission_status"] == "accepted"
    assert result["notification_status"] == "failed"


def test_staging_files_are_gone_before_the_send(
    route: _Dispatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup error after the send would lose the acceptance."""
    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.name == "enc.json":
            raise PermissionError("cannot remove")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(PermissionError):
        route.run()
    assert route.order == []


# --- The time that the engine gets ---


def test_slow_staging_shortens_the_command_when_the_run_has_time_left(
    route: _Dispatch, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upload links and credentials started with the handler, so the command must end with them."""
    upload = prepare.s3.upload_file

    def slow(*args: Any, **kwargs: Any) -> None:
        upload(*args, **kwargs)
        clock.now += 200

    monkeypatch.setattr(prepare.s3, "upload_file", slow)
    route.event["deadline_at"] = format_deadline(int(clock.now) + 3000)
    route.run()
    assert int(route.sent[0]["timeout_seconds"]) == route.event["budget"] - 200


def test_staging_that_uses_the_whole_budget_sends_nothing(
    route: _Dispatch, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        prepare.s3, "upload_file", lambda *_a, **_k: setattr(clock, "now", clock.now + 600)
    )
    route.event["deadline_at"] = format_deadline(int(clock.now) + 3000)
    with pytest.raises(DeadlineExceededError) as caught:
        route.run()
    assert route.order == []
    assert route.recorded_after(caught.value).outcome["succeeded"] is False


def test_each_read_resend_gets_the_time_that_is_left(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    harness = _ApplyHarness(monkeypatch, tmp_path, lane_mode="read", stub_engine_submit=False)
    event = {**harness.event(action="plan"), "deadline_at": format_deadline(int(clock.now) + 500)}
    event.pop("folder_pin")
    monkeypatch.setattr(
        prepare.s3, "upload_file", lambda *_a, **_k: setattr(clock, "now", clock.now + 100)
    )
    sent: list[int] = []

    def invoke(**request: Any) -> dict[str, Any]:
        body = json.loads(request["Payload"])
        sent.append(body["timeout_seconds"])
        if len(sent) < 4:
            raise _client_error("TooManyRequestsException", "Invoke", status=429)
        ack = {"status": "ok", "trigger_id": body["trigger_id"]}
        return {"Payload": io.BytesIO(json.dumps(ack).encode())}

    monkeypatch.setattr(engine, "_lambda_client", lambda: Mock(invoke=invoke))
    result = prepare.handler(event, None)
    assert sent == [400, 399, 397, 393]
    assert result["submitted_at"] == clock.now


# --- The link to the build ---


def test_slow_build_still_reaches_the_comment(codebuild: _Dispatch, clock: _Clock) -> None:
    codebuild.builds_visible_after = 7
    result = codebuild.run()
    assert codebuild.order[:3] == ["send", "accepted-row", "build-lookup"]
    assert codebuild.published[0]["codebuild_build_id"] == result["codebuild_build_id"] == _BUILD
    assert clock.slept == [1.0] * 7


def test_build_of_another_job_is_never_linked(codebuild: _Dispatch, clock: _Clock) -> None:
    codebuild.build_trigger = "another-trigger"
    result = codebuild.run()
    assert codebuild.published == []
    assert "codebuild_build_id" not in result
    assert result["notification_status"] == "skipped"
    # Sixty looks need fifty-nine waits.
    assert (codebuild.lookups, len(clock.slept)) == (60, 59)


def test_build_lookup_ends_before_the_deadline(
    codebuild: _Dispatch, clock: _Clock
) -> None:
    codebuild.builds_visible_after = 1000
    deadline = int(clock.now) + 10
    codebuild.event["deadline_at"] = format_deadline(deadline)
    assert codebuild.run()["submission_status"] == "accepted"
    assert clock.now < deadline
