# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A stopped run saves its comment first, and a delivery counts only for its own commit."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.services.render import handler as render
from src.services.render import publication as pub
from tests.helpers.comment_client import CommentClient
from tests.unit.test_render_publication_defer import (
    _InMemoryPublicationStore,
    _event,
    _patch_render_env,
)

_SHA = "a" * 40
_RUN = "1787000000000.abc12345"
_FOLDER = "infra/a"


def test_deferred_pipeline_mutation_config_stop_defers_pr_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    github = CommentClient()
    _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render.run_lock, "release_all", lambda *_a, **_k: None)
    outcome = {
        "folder": "config",
        "status": "infrastructure_error",
        "error": "configuration resolution failed",
        "succeeded": False,
    }
    ev = {
        **_event(action="apply"),
        "defer_github_publication": True,
        "outcomes": [outcome],
        "folders": [_FOLDER],
        "webhook_info": {
            **_event()["webhook_info"],
            "pipeline": "core",
            "pipeline_step_index": 2,
            "pipeline_step_count": 3,
            "pipeline_sha256": "b" * 64,
            "trigger_id": "t",
        },
    }
    deferred = render.handler(ev, None)
    assert deferred["pending_publication"] is True
    assert deferred["execution_failed"] is True
    assert deferred.get("error")
    assert github.posted == []

    delivered = render.handler(
        {
            "publish_pending_github_pr": True,
            "run_id": _RUN,
            "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "commit_hash": _SHA},
            "settings": {"ssm_openci_tf_github_token": "/token"},
        },
        None,
    )
    assert delivered.get("publication_delivered") is True
    assert len(github.posted) == 1
    assert "configuration resolution failed" in github.posted[0] or "ValidateAndResolve" in github.posted[0]


def test_publication_already_delivered_requires_delivered_at_and_matching_commit() -> None:
    from src.platform.aws.run_registry import runs as run_rows

    pending_same = {"commit_hash": _SHA, "delivered_at": 1}
    pending_other = {"commit_hash": "b" * 40, "delivered_at": None}

    assert pub.publication_already_delivered_for_pending(pending_same, commit_hash=_SHA) is True
    assert pub.publication_already_delivered_for_pending(pending_other, commit_hash=_SHA) is False
    assert pub.publication_pending_commit_mismatch(pending_other, commit_hash=_SHA) is True
    assert pub.publication_pending_commit_mismatch(pending_same, commit_hash=_SHA) is False

    monkeypatch = pytest.MonkeyPatch()

    def _get(run_id: str) -> dict[str, Any] | None:
        return pending_other if run_id == "run-a" else pending_same

    monkeypatch.setattr(run_rows, "get_run_publication_pending", _get)
    monkeypatch.setattr(pub, "get_run_publication_pending", _get)
    assert pub.publication_already_delivered("run-a", commit_hash=_SHA) is False
    assert pub.publication_pending_head_mismatch("run-a", commit_hash=_SHA) is True
    assert pub.publication_already_delivered("run-b", commit_hash=_SHA) is True
    monkeypatch.undo()


def test_a_bundle_is_absent_only_when_the_listing_has_no_such_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read of a missing object can be refused, so the read alone never proves that nothing was saved."""
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setattr(pub, "get_run_publication_pending", lambda _run: None)
    monkeypatch.setattr(pub, "get_object_bytes", lambda *_args: None)
    key = pub.publication_bundle_s3_key("org/repo", _RUN)
    listed = [f"{key}.old"]
    client = SimpleNamespace(list_objects_v2=lambda **_scope: {"Contents": [{"Key": name} for name in listed]})
    monkeypatch.setattr(pub, "s3_client", lambda: client)

    assert pub.find_saved_publication(_RUN, repo_name="org/repo", commit_hash=_SHA) is None

    listed.append(key)
    with pytest.raises(ValueError, match="cannot be read"):
        pub.find_saved_publication(_RUN, repo_name="org/repo", commit_hash=_SHA)
