# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The saved success of one folder run, as the collector leaves it in the registry and the bucket."""
from __future__ import annotations

from typing import Any

import pytest

import src.platform.aws.run_registry as run_registry
from src.domain.engine.execution_id import compose_execution_id
from src.services.render import handler as render

DIGEST = "d" * 64


def folder_item(run_id: str, folder: str, *, action: str = "apply", **fields: Any) -> dict[str, Any]:
    """The trusted Map item of the first attempt."""
    return {
        "run_id": run_id,
        "folder": folder,
        "account_id": "123456789012",
        "action": action,
        "attempt": 0,
        "execution_id": compose_execution_id(run_id, folder, 0),
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "source_plan_run_id": "1700000000400.deadbeef",
        "step_index": 0,
        **fields,
    }


def returned_success(item: dict[str, Any], *, attempt: int = 0) -> dict[str, Any]:
    """What the folder run returns for a recorded success."""
    exec_id = compose_execution_id(item["run_id"], item["folder"], attempt)
    return {"Output": {
        "exec_id": exec_id, "succeeded": True, "attempt": attempt, "manifest_sha256": DIGEST, "pointers": {},
    }}


def record_success(monkeypatch: pytest.MonkeyPatch, item: dict[str, Any], *, attempt: int = 0) -> dict[str, Any]:
    """Save the success of ``attempt`` and return the matching child output."""
    child = returned_success(item, attempt=attempt)
    exec_id, uri = child["Output"]["exec_id"], f"s3://tmp/{attempt}/manifest.json"
    row = {
        "folder": item["folder"], "execution_id": exec_id, "account_id": item["account_id"], "attempt": attempt,
        "status": "succeeded", "manifest_sha256": DIGEST, "manifest_s3_uri": uri,
    }
    manifest = {
        name: item[name] for name in ("run_id", "repo_name", "commit_hash", "account_id", "folder", "action", "source_plan_run_id")
    } | {"execution_id": exec_id, "attempt": attempt, "manifest_sha256": DIGEST}
    sent = {number: {"execution_id": exec_id, "attempt": number} for number in range(attempt + 1)}
    monkeypatch.setattr(run_registry, "get_folder_submission", lambda _run, _folder, number: sent.get(number))
    monkeypatch.setattr(run_registry, "get_folder_attempt", lambda _run, _folder, number: row if number == attempt else None)
    monkeypatch.setattr(render, "_saved_manifest", {uri: manifest}.get)
    return child
