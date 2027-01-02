# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pinned plan lookup must honor UTC expiry at apply and destroy."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from src.domain.engine.artifact_paths import build_folder_artifact_keys, expected_destroy_plan_artifact_uris
from src.domain.engine.manifest import _canonical_manifest_digest
from src.domain.intent.plan_lookup import _folder_plan_sha256
from tests.unit.manifest_fixtures import committed_success_plan_manifest, plan_metadata_dict


def _trusted_plan_pin_fixture(
    monkeypatch: pytest.MonkeyPatch,
    *,
    required_plan_action: str,
    artifact_name: str,
    metadata_name: str,
    metadata_action: str,
    fixed_now: datetime,
    metadata_expires_at: str,
) -> tuple[str, str, str, str, str, str, str]:
    run_id = "1700000000200.deadbeef"
    folder = "infra/a"
    commit_hash = "a" * 40
    account_id = "123456789012"
    exec_id = f"{run_id}.{folder.replace('/', '_')[:20]}"
    plan_body = b"saved-plan-bytes"
    tmp_bucket = "tmp-bucket"
    manifest = committed_success_plan_manifest(
        execution_id=exec_id,
        tmp_bucket=tmp_bucket,
        run_id=run_id,
        commit_hash=commit_hash,
        account_id=account_id,
        folder=folder,
        attempt=0,
        action=metadata_action,
    )
    destroy_expected = None
    if metadata_action == "plan_destroy":
        destroy_expected = expected_destroy_plan_artifact_uris(
            bucket=tmp_bucket,
            repo_name="org/repo",
            run_id=run_id,
            folder_path=folder,
        )
        folder_keys = build_folder_artifact_keys(
            repo_name="org/repo", run_id=run_id, folder_path=folder
        )
        destroy_plan_out_uri = f"s3://{tmp_bucket}/{folder_keys.destroy_plan_out}"
        kept: list[dict] = []
        for entry in manifest["entries"]:
            name = entry["name"]
            if name in {"tf/plan.out", "tfsec.json", "tfsec.output", "infracost.json", "infracost.output"}:
                continue
            if name == "plan.tfplan":
                entry["name"] = "destroy.plan.tfplan"
                entry["s3_uri"] = destroy_expected.plan
            elif name == "plan.tfplan.sha256":
                entry["name"] = "destroy.plan.tfplan.sha256"
                entry["s3_uri"] = destroy_expected.checksum
            elif name == "plan-metadata.json":
                entry["name"] = "destroy-plan-metadata.json"
                entry["s3_uri"] = destroy_expected.metadata
            kept.append(entry)
        kept.append(
            {
                "name": "destroy.plan.out",
                "s3_uri": destroy_plan_out_uri,
                "content_type": "text/plain",
                "size": 1,
                "checksum": "a" * 64,
                "expires_at": kept[0]["expires_at"],
            }
        )
        manifest["entries"] = kept
    metadata = plan_metadata_dict(
        bucket=tmp_bucket,
        repo_name="org/repo",
        run_id=run_id,
        commit_hash=commit_hash,
        account_id=account_id,
        folder=folder,
        action=metadata_action,
        plan_body=plan_body,
    )
    metadata["expires_at"] = metadata_expires_at
    metadata["created_at"] = "2026-06-14T00:00:00Z"
    if destroy_expected is not None:
        metadata["plan_s3_uri"] = destroy_expected.plan
        metadata["sha256_s3_uri"] = destroy_expected.checksum
        metadata["metadata_s3_uri"] = destroy_expected.metadata
    committed_metadata_body = (
        json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    )
    entry_expires = "2026-08-12T00:00:00Z"
    plan_checksum = hashlib.sha256(plan_body).hexdigest()
    metadata_checksum = hashlib.sha256(committed_metadata_body).hexdigest()
    for entry in manifest["entries"]:
        entry["expires_at"] = entry_expires
        if entry["name"] == artifact_name:
            entry["checksum"] = plan_checksum
            entry["size"] = len(plan_body)
        if entry["name"] == metadata_name:
            entry["checksum"] = metadata_checksum
            entry["size"] = len(committed_metadata_body)
    manifest["manifest_sha256"] = _canonical_manifest_digest(manifest)

    class _Clock:
        @staticmethod
        def now(tz=None):
            return fixed_now if tz else fixed_now.replace(tzinfo=None)

        fromisoformat = datetime.fromisoformat

    monkeypatch.setenv("TMP_BUCKET_NAME", tmp_bucket)
    monkeypatch.setenv("PLAN_RETENTION_DAYS", "1")
    monkeypatch.setattr("src.domain.intent.plan_lookup.datetime", _Clock)
    monkeypatch.setattr(
        "src.domain.intent.plan_lookup.get_folder_record",
        lambda *_args, **_kwargs: {
            "status": "succeeded",
            "manifest_sha256": manifest["manifest_sha256"],
        },
    )
    monkeypatch.setattr(
        "src.domain.intent.plan_lookup.get_run",
        lambda *_args, **_kwargs: {"repo_name": "org/repo"},
    )
    monkeypatch.setattr(
        "src.domain.intent.plan_lookup.get_bounded_json",
        lambda _bucket, key, _limit: manifest if key.endswith("manifest.json") else None,
    )

    def read_bytes(_bucket: str, key: str, max_bytes: int) -> bytes | None:
        if key.endswith(metadata_name):
            body = committed_metadata_body
        elif key.endswith(artifact_name):
            body = plan_body
        elif key.endswith(".sha256"):
            body = (plan_checksum + "\n").encode()
        else:
            return b"x" if max_bytes >= 1 else None
        return body if len(body) <= max_bytes else None

    monkeypatch.setattr("src.domain.intent.plan_lookup.get_object_bytes", read_bytes)
    return (
        run_id,
        folder,
        artifact_name,
        required_plan_action,
        commit_hash,
        account_id,
        plan_checksum,
    )


@pytest.mark.parametrize(
    ("required_plan_action", "artifact_name", "metadata_name", "metadata_action"),
    [
        ("plan", "plan.tfplan", "plan-metadata.json", "plan"),
        (
            "plan_destroy",
            "destroy.plan.tfplan",
            "destroy-plan-metadata.json",
            "plan_destroy",
        ),
    ],
)
def test_folder_plan_sha256_accepts_pin_before_utc_midnight_expiry(
    monkeypatch: pytest.MonkeyPatch,
    required_plan_action: str,
    artifact_name: str,
    metadata_name: str,
    metadata_action: str,
) -> None:
    fixed = datetime(2026, 6, 14, 23, 59, 59, tzinfo=timezone.utc)
    run_id, folder, artifact_name, required_plan_action, commit_hash, account_id, plan_checksum = (
        _trusted_plan_pin_fixture(
            monkeypatch,
            required_plan_action=required_plan_action,
            artifact_name=artifact_name,
            metadata_name=metadata_name,
            metadata_action=metadata_action,
            fixed_now=fixed,
            metadata_expires_at="2026-06-15T00:00:00Z",
        )
    )
    assert (
        _folder_plan_sha256(
            run_id,
            folder,
            artifact_name,
            required_plan_action=required_plan_action,
            commit_hash=commit_hash,
            account_id=account_id,
            expected_tf_runtime="tofu:1.10.6",
            repo_name="org/repo",
        )
        == plan_checksum
    )


@pytest.mark.parametrize(
    ("required_plan_action", "artifact_name", "metadata_name", "metadata_action"),
    [
        ("plan", "plan.tfplan", "plan-metadata.json", "plan"),
        (
            "plan_destroy",
            "destroy.plan.tfplan",
            "destroy-plan-metadata.json",
            "plan_destroy",
        ),
    ],
)
def test_folder_plan_sha256_rejects_pin_at_utc_midnight_expiry(
    monkeypatch: pytest.MonkeyPatch,
    required_plan_action: str,
    artifact_name: str,
    metadata_name: str,
    metadata_action: str,
) -> None:
    fixed = datetime(2026, 6, 15, 0, 0, 0, tzinfo=timezone.utc)
    run_id, folder, artifact_name, required_plan_action, commit_hash, account_id, _plan_checksum = (
        _trusted_plan_pin_fixture(
            monkeypatch,
            required_plan_action=required_plan_action,
            artifact_name=artifact_name,
            metadata_name=metadata_name,
            metadata_action=metadata_action,
            fixed_now=fixed,
            metadata_expires_at="2026-06-15T00:00:00Z",
        )
    )
    assert (
        _folder_plan_sha256(
            run_id,
            folder,
            artifact_name,
            required_plan_action=required_plan_action,
            commit_hash=commit_hash,
            account_id=account_id,
            expected_tf_runtime="tofu:1.10.6",
            repo_name="org/repo",
        )
        is None
    )