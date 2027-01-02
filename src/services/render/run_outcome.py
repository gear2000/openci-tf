# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The one sentence that the Step Functions console shows for how a run ended.

The sentences are fixed. Only folder names are inserted. Recorded error text stays in the
pull request comment and the run files.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from src.domain.run.outcome import is_config_failure
from src.platform.aws.run_registry import FolderEvidence

# The outer state has little room after a full Map, so the sentence is short by contract.
MAX_OUTCOME_CAUSE_BYTES = 300
_MAX_FOLDER_CHARS = 120


def _folder(name: object) -> str:
    text = str(name).encode("ascii", "replace").decode("ascii")
    return f"'{text if len(text) <= _MAX_FOLDER_CHARS else text[: _MAX_FOLDER_CHARS - 3] + '...'}'"


def _failed(folder: object) -> str:
    return f"Folder {_folder(folder)} failed. Its run files have the recorded error."


def _unknown(folder: object) -> str:
    return f"The result of folder {_folder(folder)} is unknown. Check it before you run it again."


def missing_folders(event: dict[str, Any], outcomes: list[dict[str, Any]], skipped: list[dict[str, Any]]) -> list[str]:
    """Return resolved folders that came back with no result at all."""
    if any(is_config_failure(item) for item in outcomes):
        return []
    returned = {item.get("folder") for item in [*outcomes, *skipped]}
    return [folder for folder in event.get("folders") or [] if isinstance(folder, str) and folder not in returned]


def finished_run_cause(
    event: dict[str, Any], outcomes: list[dict[str, Any]], skipped: list[dict[str, Any]], *, blocked: bool
) -> str:
    """Say how a run ended that got a result for its folders. The first folder in run order is named."""
    busy = next((item["busy"] for item in outcomes if item.get("busy")), None)
    if blocked:
        holder = busy or next(iter(skipped), {})
        return f"Another run holds folder {_folder(holder.get('folder'))}. Nothing failed in this run."
    if any(is_config_failure(item) for item in outcomes):
        return "The folders or their configuration could not be resolved. No folder was started."
    if missing := missing_folders(event, outcomes, skipped):
        return _unknown(missing[0])
    for item in outcomes:
        if item.get("succeeded") is not True and item.get("status") != "succeeded":
            reported = item.get("status") in {None, "failed"} and item.get("succeeded") is False
            return _failed(item.get("folder")) if reported else _unknown(item.get("folder"))
    if skipped:
        return f"Another run holds folder {_folder(skipped[0].get('folder'))}. Nothing failed in this run."
    return "Every folder succeeded."


def stopped_run_cause(failure: dict[str, Any], evidence: Iterable[FolderEvidence]) -> str:
    """Name the first folder whose own record explains the stop, otherwise keep what the workflow saw.

    A folder without any record proves nothing, so it is never named as the cause.
    """
    for item in evidence:
        status = (item.record or {}).get("status")
        if item.lost or status == "unknown":
            return _unknown(item.folder)
        if status == "succeeded":
            continue
        if item.record is not None:
            return _failed(item.folder)
        break
    first = failure.get("first_cause")
    if isinstance(first, str) and first and len(first.encode("utf-8")) <= MAX_OUTCOME_CAUSE_BYTES:
        return first
    return f"The run stopped at {failure.get('failed_step')}."
