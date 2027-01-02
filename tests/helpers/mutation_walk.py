# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Follow a rendered apply or destroy graph with the real render and finalize handlers.

The approval and the resolution are stand-ins that return what those two lambdas return. Each
folder run is a fake that leaves the submission, row and manifest of its ending behind.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ReadTimeoutError

from src.core.errors import LockHeldError
from src.domain.engine.execution_id import compose_execution_id
from src.domain.engine.outer_map_state import build_compact_resolve_result
from src.platform.aws import run_registry
from src.platform.aws.run_registry import pipeline_aggregate
from src.platform.aws.run_registry.step_index import registry_step_index_from_state
from src.services.render import handler as render
from src.services.render import publication as render_publication
from tests.helpers.read_outer_walk import ACCOUNT, RUN_ID, ReadRun

PLAN_RUN_ID = "1787660100000.deadbeef"
PROMPT, REQUEST = 900, 901


class MutationRun(ReadRun):
    """One confirmed apply or destroy run, and what it leaves behind.

    ``endings`` says how a folder ends: ``ok``, ``failed``, ``lost`` (accepted, never answered),
    ``retried`` (the second attempt succeeds), ``unsaved`` (claims a success without a row) or
    ``overtaken`` (an old success returns although a second attempt was accepted).
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clone: Path, folders: list[str]) -> None:
        super().__init__(monkeypatch, clone, folders)
        self.endings: dict[str, str] = {}
        self.started: list[str] = []
        self.manifests: dict[str, dict[str, Any]] = {}
        self.credits: list[int] = []
        self.credit_refused = False
        self.approval: dict[str, Any] = {"intent_confirmed": True}
        # The reply of this save is lost after the write, or the write itself fails.
        self.lost_save_reply: str | None = None
        self.github.comments.update({PROMPT: "prompt", REQUEST: "/apply"})
        monkeypatch.setattr(render, "_saved_manifest", self.manifests.get)
        # The output texts of the comment have their own tests.
        monkeypatch.setattr(render, "_verified_manifest", lambda *_args, **_scope: None)
        monkeypatch.setattr(render, "list_text_prefix", lambda *_: {})
        monkeypatch.setattr(pipeline_aggregate, "get_pipeline_aggregate_state", lambda **_: None)
        monkeypatch.setattr(pipeline_aggregate, "save_pipeline_aggregate_state", lambda **_: None)
        monkeypatch.setattr(run_registry, "mark_pipeline_checkpoint_succeeded", self._credit)
        monkeypatch.setattr(render_publication, "mark_publication_checkpoint_granted", self._note_credit)
        put_pointer, put_bundle = render_publication.put_run_publication_pending, render_publication.put_text
        mark_delivered = render_publication.mark_run_publication_delivered
        monkeypatch.setattr(render_publication, "put_run_publication_pending", self._losing("pointer", put_pointer))
        monkeypatch.setattr(render_publication, "put_text", self._losing("bundle", put_bundle))
        monkeypatch.setattr(
            render_publication, "mark_run_publication_delivered", self._losing("delivered", mark_delivered)
        )

    def _losing(self, name: str, write: Any) -> Any:
        def call(*args: Any, **fields: Any) -> Any:
            if self.lost_save_reply == f"no {name}":
                raise ReadTimeoutError(endpoint_url=f"{name} was not written")
            written = write(*args, **fields)
            if self.lost_save_reply == name:
                self.lost_save_reply = None
                raise ReadTimeoutError(endpoint_url=f"the reply for the {name} was lost")
            return written

        return call

    def _credit(self, _run: str, *, step_index: int, **_fields: Any) -> bool:
        if self.credit_refused or self.run["status"] != "succeeded":
            return False
        self.credits.append(step_index)
        return True

    def _note_credit(self, run_id: str, *, commit_hash: str) -> bool:
        self._publication_pending[run_id]["checkpoint_granted_at"] = 1
        return True

    def _end_run(self, _run: str, status: str, *, drift_detected: bool | None = None) -> None:
        """A finished run keeps its first status, as in the registry."""
        if self.run["status"] not in {"running", status}:
            raise ValueError(f"run is already {self.run['status']}")
        self.run.update(status=status)

    def _lambda(self, function: str, payload: dict[str, Any]) -> Any:
        if function == "confirm":
            return {**payload, **self.approval}
        if function == "resolve":
            return self._resolved(payload)
        return super()._lambda(function, payload)

    def _resolved(self, event: dict[str, Any]) -> dict[str, Any]:
        items = []
        for number, folder in enumerate(event["folders"], start=1):
            execution_id = compose_execution_id(RUN_ID, folder, 0)
            try:
                self._acquire(None, "", folder, execution_id)
            except LockHeldError as error:
                self._release_all(None, RUN_ID)
                raise RuntimeError("folder is locked") from error
            items.append({
                "run_id": RUN_ID, "folder": folder, "account_id": ACCOUNT, "action": event["action"], "attempt": 0,
                "budget": 440, "deadline_at": "2999-01-01T00:00:00Z", "execution_id": execution_id,
                "account_binding": ["openci-tf-executor-poweruser", None, "openci-tf-0123456789abcdef", 3600],
                "folder_config": {"version": 1, "account_alias": "target", "timeout": 300},
                "upstream_urls": event["settings"]["upstream_urls"], "repo_name": "org/repo",
                "git_url": "https://github.com/org/repo.git", "commit_hash": "a" * 40, "rules_commit": None,
                "rules_tree": None, "ssm_openci_tf_github_token": "/openci-tf/github/token",
                "ssm_infracost_api_key": "", "pipeline_plan_focus": False, "folder_pin": {"account_id": ACCOUNT},
                "source_plan_run_id": PLAN_RUN_ID, "grace_seconds": 0,
                "command_context": {"folder_number": number, "folder_count": len(event["folders"])},
            })
        return build_compact_resolve_result(
            {**event, "deadline_at": "2999-01-01T00:00:00Z", "no_op_reason": None, "pipeline_plan_focus": False},
            run_id=RUN_ID, full_items=items, skipped=[],
        )

    def _child(self, item: dict[str, Any]) -> dict[str, Any]:
        folder, ending = item["folder"], self.endings.get(item["folder"], "ok")
        self.started.append(folder)
        self._send(item, 0)
        if ending == "lost":
            raise RuntimeError("the folder run ended without an answer")
        if ending == "retried":
            self._save(item, 0, succeeded=False, retried=True)
            self._send(item, 1)
        if ending == "overtaken":
            self._send(item, 1)
        return self._save(item, int(ending == "retried"), succeeded=ending != "failed", kept=ending != "unsaved")

    def _send(self, item: dict[str, Any], attempt: int) -> None:
        self.submissions[item["folder"], attempt] = {
            "execution_id": compose_execution_id(RUN_ID, item["folder"], attempt), "account_id": ACCOUNT,
            "attempt": attempt, "status": "accepted",
        }

    def _save(
        self, item: dict[str, Any], attempt: int, *, succeeded: bool, kept: bool = True, retried: bool = False
    ) -> dict[str, Any]:
        folder, digest = item["folder"], "d" * 64
        exec_id = compose_execution_id(RUN_ID, folder, attempt)
        uri = f"s3://tmp/{exec_id}/manifest.json"
        self.manifests[uri] = {
            "run_id": RUN_ID, "repo_name": "org/repo", "commit_hash": "a" * 40, "account_id": ACCOUNT,
            "folder": folder, "action": item["action"], "source_plan_run_id": PLAN_RUN_ID, "attempt": attempt,
            "execution_id": exec_id, "manifest_sha256": digest,
        }
        if kept:
            self._put_row(
                folder=folder, execution_id=exec_id, account_id=ACCOUNT, attempt=attempt, manifest_s3_uri=uri,
                manifest_sha256=digest, step_index=registry_step_index_from_state(item["step_index"]),
                status="retried" if retried else "succeeded" if succeeded else "failed",
            )
        output = {
            "exec_id": exec_id, "succeeded": succeeded, "attempt": attempt, "pointers": {}, "manifest_sha256": digest,
        }
        return {"Output": output if succeeded else {**output, "error": "exit 1"}}

    def start(self, definition: dict[str, Any], *, action: str, **event: Any) -> str:
        event = {
            "intent_confirm": True, "requested_comment_id": REQUEST, "requested_comment_body": f"/{action}",
            "intent_comment_id": PROMPT, "consumed_confirm_token": "token", **event,
        }
        return super().start(definition, action=action, **event)
