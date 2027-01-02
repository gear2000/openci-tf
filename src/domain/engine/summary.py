# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Step Functions-safe result summaries and the check of one returned folder result."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from src.core.errors import ConfigResolutionError
from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.engine.artifact_limits import (
    MAX_OUTER_CHILD_ERROR_CHARS,
    MAX_OUTER_CHILD_ERROR_JSON_BYTES,
    MAX_OUTER_MAP_OUTCOME_BYTES,
)
from src.domain.engine.execution_id import compose_execution_id
from src.domain.engine.inner_state import serialized_state_bytes
from src.domain.engine.manifest import validate_manifest_binding
from src.domain.engine.result import ExecutionResult

# Backward-compatible alias retained for tests documenting the complete-child cap seam.
MAX_SUMMARY_BYTES = MAX_OUTER_MAP_OUTCOME_BYTES

_MUTATION_ACTIONS = frozenset({"apply", "destroy"})
_IDENTITY_MISMATCH = "child execution identity mismatch"
_NESTED_EXECUTION_FAILED = "nested execution failed"
_MALFORMED_CHILD_OUTPUT = "malformed child execution output"
_NOT_COMMITTED = "no saved success for this attempt"
_NEWER_ATTEMPT = "a newer attempt has no confirmed result"
_EVIDENCE_MISMATCH = "saved evidence does not match this run"
# Fixed texts for the console. Recorded error text stays in the run files and the pull request.
_COMMAND_FAILED = "the command did not succeed"
_RESULT_UNKNOWN = "its result is unknown"
_STOP_REASONS = {_NESTED_EXECUTION_FAILED: "the folder run stopped without returning a result"}

FolderRowLookup = Callable[[str, str, int], dict[str, Any] | None]
ManifestLookup = Callable[[str], dict[str, Any] | None]


def bounded_error_text(error: str | None) -> str | None:
    """Backward-compatible error helper backed by the terminal evidence policy."""
    if error is None:
        return None
    bounded = redact_and_bound_terminal_evidence(error)
    if not isinstance(bounded, str):
        raise TypeError("terminal error redactor must return a string")
    if len(bounded) > MAX_OUTER_CHILD_ERROR_CHARS:
        raise ValueError("terminal error exceeds outer child character bound")
    # The shared redactor's encoded string bound is the same 260-byte ASL seam.
    if len(json.dumps(bounded, separators=(",", ":")).encode("utf-8")) > MAX_OUTER_CHILD_ERROR_JSON_BYTES:
        raise ValueError("terminal error exceeds outer child encoded bound")
    return bounded


def bounded_summary(
    result: ExecutionResult,
    pointers: dict[str, str],
    credential_expired: bool = False,
    attempt: int | None = None,
) -> dict[str, object]:
    summary: dict[str, object] = {
        "exec_id": result.trigger_id,
        "succeeded": result.succeeded,
        "pointers": pointers,
    }
    bounded = bounded_error_text(result.error)
    if bounded is not None:
        summary["error"] = bounded
    if credential_expired:
        summary["credential_expired"] = True
    if isinstance(attempt, int) and not isinstance(attempt, bool):
        summary["attempt"] = attempt
    return summary


def build_outer_map_outcome(
    *,
    folder: str,
    account_id: str,
    execution_id: str,
    output: dict[str, object] | None = None,
    status: str | None = None,
    error: str | None = None,
    attempt: int | None = None,
    succeeded: bool | None = None,
    step_index: int | None = None,
) -> dict[str, object]:
    """Build one outer Map outcome using the production merge or infrastructure-error shape."""
    if output is not None:
        outcome = {
            "folder": folder,
            "account_id": account_id,
            "execution_id": execution_id,
            "output": output,
        }
        if isinstance(step_index, int) and not isinstance(step_index, bool):
            outcome["step_index"] = step_index
        return outcome
    outcome: dict[str, object] = {
        "folder": folder,
        "account_id": account_id,
        "execution_id": execution_id,
        "status": status or "infrastructure_error",
        "succeeded": False if succeeded is None else succeeded,
        "error": bounded_error_text(error) or "infrastructure error",
    }
    if isinstance(attempt, int) and not isinstance(attempt, bool):
        outcome["attempt"] = attempt
    if isinstance(step_index, int) and not isinstance(step_index, bool):
        outcome["step_index"] = step_index
    return outcome


def validate_outer_map_outcome(outcome: dict[str, object]) -> None:
    """Reject a single outer Map child outcome that cannot fit Step Functions state."""
    size = serialized_state_bytes(outcome)
    if size > MAX_OUTER_MAP_OUTCOME_BYTES:
        raise ConfigResolutionError(
            f"outer map outcome exceeds Step Functions budget ({size} bytes)"
        )


def validate_outer_child_output(
    output: dict[str, object],
    *,
    folder: str,
    account_id: str,
    execution_id: str,
) -> None:
    """Reject a complete child output once every required field has been attached."""
    validate_outer_map_outcome(
        build_outer_map_outcome(
            folder=folder,
            account_id=account_id,
            execution_id=execution_id,
            output=output,
        )
    )


class _UnprovenResult(ValueError):
    """The returned record cannot be trusted as the result of this folder and attempt."""


def _claimed_attempt(state: dict[str, Any], output: dict[str, Any]) -> int:
    """Return the attempt that produced this output. The child may replace attempt 0 once."""
    run_id, folder = str(state["run_id"]), str(state["folder"])
    attempts = {compose_execution_id(run_id, folder, attempt): attempt for attempt in (0, 1)}
    exec_id, declared = output.get("exec_id"), output.get("attempt")
    if not isinstance(exec_id, str) or exec_id not in attempts:
        raise _UnprovenResult(_IDENTITY_MISMATCH)
    if declared is not None and (type(declared) is not int or declared != attempts[exec_id]):
        raise _UnprovenResult(_IDENTITY_MISMATCH)
    return attempts[exec_id]


def _require_committed_success(
    state: dict[str, Any],
    output: dict[str, Any],
    attempt: int,
    *,
    submission_lookup: FolderRowLookup,
    attempt_lookup: FolderRowLookup,
    manifest_lookup: ManifestLookup,
) -> None:
    """Prove a mutation success from the immutable attempt row and the manifest that it pins."""
    run_id, folder, account_id = str(state["run_id"]), str(state["folder"]), str(state["account_id"])
    record = attempt_lookup(run_id, folder, attempt)
    if not record or record.get("status") != "succeeded":
        raise _UnprovenResult(_NOT_COMMITTED)
    if attempt == 0 and (submission_lookup(run_id, folder, 1) or attempt_lookup(run_id, folder, 1)):
        raise _UnprovenResult(_NEWER_ATTEMPT)
    digest, uri = record.get("manifest_sha256"), record.get("manifest_s3_uri")
    if (
        record.get("execution_id") != output["exec_id"]
        or record.get("account_id") != account_id
        or not isinstance(digest, str)
        or digest != output.get("manifest_sha256")
        or not isinstance(uri, str)
    ):
        raise _UnprovenResult(_EVIDENCE_MISMATCH)
    manifest = manifest_lookup(uri)
    if (
        manifest is None
        or manifest.get("manifest_sha256") != digest
        or manifest.get("execution_id") != output["exec_id"]
        or manifest.get("source_plan_run_id") != state.get("source_plan_run_id")
    ):
        raise _UnprovenResult(_EVIDENCE_MISMATCH)
    try:
        validate_manifest_binding(
            manifest,
            run_id=run_id,
            repo_name=str(state.get("repo_name")),
            commit_hash=str(state.get("commit_hash")),
            account_id=account_id,
            folder=folder,
            action=str(state["action"]),
            attempt=attempt,
        )
    except ValueError as error:
        raise _UnprovenResult(_EVIDENCE_MISMATCH) from error


def _reported_stop_reason(
    state: dict[str, Any], output: dict[str, Any], attempt: int, attempt_lookup: FolderRowLookup
) -> str:
    """Say that the command failed only when the saved row of this attempt says so.

    A command can succeed and lose only its uploads. Its row is ``unknown`` and not ``failed``.
    """
    record = attempt_lookup(str(state["run_id"]), str(state["folder"]), attempt) or {}
    confirmed = record.get("status") == "failed" and record.get("execution_id") == output["exec_id"]
    return _COMMAND_FAILED if confirmed else _RESULT_UNKNOWN


def build_keep_folder_map_outcome(
    state: dict[str, Any],
    *,
    submission_lookup: FolderRowLookup,
    attempt_lookup: FolderRowLookup,
    manifest_lookup: ManifestLookup,
) -> dict[str, object]:
    """Check one returned folder record and shape it for the outer Map.

    The trusted item supplies the run, folder, account, action and plan. An unproven record becomes
    an infrastructure error under the item's own identity, so a foreign identity never travels on.
    A mutation that may not continue also carries ``stop_reason``, a fixed text for the console.
    """
    step_index = state.get("step_index")
    identity: dict[str, Any] = {
        "folder": str(state["folder"]),
        "account_id": str(state["account_id"]),
        "step_index": step_index if type(step_index) is int else None,
    }
    mutation = state.get("action") in _MUTATION_ACTIONS
    reason: str | None = None
    try:
        if state.get("child_execution") is None:
            raise _UnprovenResult(_NESTED_EXECUTION_FAILED)
        child = state["child_execution"]
        output = child.get("Output") if isinstance(child, dict) else None
        if not isinstance(output, dict) or type(output.get("succeeded")) is not bool:
            raise _UnprovenResult(_MALFORMED_CHILD_OUTPUT)
        attempt = _claimed_attempt(state, output)
        if mutation and output["succeeded"]:
            _require_committed_success(
                state,
                output,
                attempt,
                submission_lookup=submission_lookup,
                attempt_lookup=attempt_lookup,
                manifest_lookup=manifest_lookup,
            )
    except _UnprovenResult as error:
        reason = _STOP_REASONS.get(str(error), str(error))
        outcome = build_outer_map_outcome(
            **identity,
            execution_id=str(state["execution_id"]),
            status="infrastructure_error",
            succeeded=False,
            error=str(error),
            attempt=state.get("attempt"),
        )
    else:
        outcome = build_outer_map_outcome(**identity, execution_id=str(output["exec_id"]), output=output)
        if mutation and not output["succeeded"]:
            reason = _reported_stop_reason(state, output, attempt, attempt_lookup)
    if mutation and reason is not None:
        outcome["stop_reason"] = reason
    validate_outer_map_outcome(outcome)
    return outcome
