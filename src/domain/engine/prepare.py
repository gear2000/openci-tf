# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Testable atomic package preparation and engine submission sequence."""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError, ConnectionError, HTTPClientError

from src.core.errors import EngineAckError
from src.core.logging import get_logger
from src.domain.engine.byte_budget import check_payload_size
from src.domain.engine.result import has_credential_expiry_signature
from src.domain.engine.step_terminal import ENGINE_SUBMISSION_UNKNOWN

logger = get_logger(__name__)

_EXPIRED_CODES = frozenset({"ExpiredToken", "ExpiredTokenException"})


def _was_refused(error: ClientError) -> bool:
    """True when the service refused the only request, so the engine has no job from it."""
    code = error.response.get("Error", {}).get("Code")
    metadata = error.response.get("ResponseMetadata", {})
    return (
        error.operation_name in {"Invoke", "StartExecution"}
        # An execution with this trigger ID exists, so an earlier send arrived.
        and code != "ExecutionAlreadyExists"
        and metadata.get("HTTPStatusCode", 0) < 500
        # The answer to the first of several sends is not known.
        and not metadata.get("RetryAttempts")
        # Only the expiry code itself may allow the caller's credential retry.
        and (code in _EXPIRED_CODES or not has_credential_expiry_signature(str(error)))
    )


def _was_throttled(error: ClientError) -> bool:
    return (
        error.operation_name == "Invoke"
        and error.response.get("Error", {}).get("Code") == "TooManyRequestsException"
        and error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 429
        and error.response["ResponseMetadata"].get("RetryAttempts") == 0
    )


def _submit_with_init_backoff(
    payload: dict[str, Any],
    submit: Callable[[dict[str, Any]], object],
    pre_submit: Callable[[], None] | None,
) -> tuple[object, float]:
    """Send until the engine answers. Only a send that the service refused raises its error."""
    # Match the run-folder Lambda throttle policy for the marker probe. Only a rejected
    # read Invoke is safe to repeat. Mutations use StartExecution.
    delays = iter((1, 2, 4))
    while True:
        if pre_submit is not None:
            pre_submit()
        submitted_at = time.time()
        try:
            return submit(payload), submitted_at
        except ClientError as error:
            if not _was_refused(error):
                raise _unknown_outcome(payload, error) from None
            delay = next(delays, None) if _was_throttled(error) else None
            if delay is None:
                raise
        except (ConnectionError, HTTPClientError, RuntimeError) as error:
            raise _unknown_outcome(payload, error) from None
        if pre_submit is not None:
            pre_submit()
        time.sleep(delay)


def _unknown_outcome(payload: dict[str, Any], error: Exception) -> EngineAckError:
    """The engine may have the job. This error never permits another send."""
    logger.error(
        "%s: %s",
        ENGINE_SUBMISSION_UNKNOWN,
        error if isinstance(error, EngineAckError) else type(error).__name__,
        extra={"trigger_id": payload.get("trigger_id")},
    )
    return EngineAckError(ENGINE_SUBMISSION_UNKNOWN)


def prepare_and_submit(
    *,
    payload: dict[str, Any],
    secrets: dict[str, str],
    encrypt: Callable[[str], str],
    package: Callable[[str], str],
    upload: Callable[[str], None],
    submit: Callable[[dict[str, Any]], object],
    pre_submit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Encrypt, upload and clean up, then send to the engine as the last step.

    Nothing that can fail follows an accepted send. A refused send raises the error of
    the service. Any other failed send may have reached the engine, so it raises
    ``EngineAckError`` and must not be repeated.
    """
    check_payload_size(json.dumps(payload, separators=(",", ":")).encode())
    fd, plain = tempfile.mkstemp(prefix="openci-tf-secrets-", suffix=".json")
    encrypted = archive = None
    try:
        with open(fd, "w", closefd=True) as handle:
            json.dump(secrets, handle)
        encrypted = encrypt(plain)
        archive = package(encrypted)  # package must write secrets.enc.json
        upload(archive)
    finally:
        # A warm Lambda keeps /tmp, so nothing of one folder may stay behind.
        for path in (plain, encrypted, archive):
            if path is not None:
                Path(path).unlink(missing_ok=True)
    ack, submitted_at = _submit_with_init_backoff(payload, submit, pre_submit)
    result: dict[str, Any] = {"payload": payload, "submitted_at": submitted_at}
    if isinstance(ack, dict):
        for key in ("engine_execution_arn", "codebuild_build_id"):
            if key in ack:
                result[key] = ack[key]
    return result
