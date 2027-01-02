# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run one folder from the generated script to its registry row.

The script, ProbeDone, Collect and the failure writer are the real ones. The Terraform
tool, curl, S3 and DynamoDB are fakes. The result file has the engine's format.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.domain.cmd_builder import script_generator
from src.domain.cmd_builder.script_generator import ScriptParams, render
from src.domain.engine.artifact_paths import (
    artifact_env_suffix,
    artifact_names,
    build_folder_artifact_keys,
    expected_destroy_plan_artifact_uris,
    expected_plan_artifact_uris,
    text_artifact_keys,
)
from src.domain.engine.execution_id import compose_execution_id
from src.domain.engine.manifest import validate_manifest_schema
from src.domain.engine.plan_artifacts import plan_retention_days
from src.platform.aws import run_registry, s3
from src.services.run_folder import collect, poll_done, write_failure_manifest
from tests.helpers.inner_run_folder_state import collect_task_parameters

RUN_ID = "1800000000500.782994e3"
_REPO, _FOLDER, _ACCOUNT, _COMMIT = "org/repo", "infra/a", "123456789012", "a" * 40
_URL = "https://s3/"

_CURL = r'''#!/usr/bin/env bash
url="${@: -1}"; key="${url#https://s3/}"; name="${key##*/}"; body=/dev/null; file=""; type=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) body="$2"; shift ;;
    -H) type="${2#Content-Type: }"; shift ;;
    --upload-file) file="$2"; shift ;;
  esac
  shift
done
if [ "$DENY" = all ] || [[ " $DENY " == *" $name "* ]]; then
  echo '<Error><Code>AccessDenied</Code><Message>Request has expired</Message></Error>' > "$body"
  printf 403
elif [ -n "$file" ]; then
  mkdir -p "$(dirname "$STORE/$key")"
  cp "$file" "$STORE/$key"; printf '%s' "$type" > "$STORE/$key.type"; printf 200
elif [ -f "$STORE/$key" ]; then
  cp "$STORE/$key" "$body"; printf 200
else
  printf 404
fi
'''

_TOOL = '''#!/usr/bin/env bash
case "$1" in
  plan) for arg in "$@"; do case "$arg" in -out=*) printf binary-plan > "${arg#-out=}" ;; esac; done ;;
esac
if [ -f "$STEPS/$1" ]; then source "$STEPS/$1"; else echo "$1 ok"; fi
'''


class FakeS3:
    """The S3 calls of this run, on a dictionary."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.denied: set[str] = set()

    def _get(self, key: str, bucket: str, operation: str) -> tuple[bytes, str]:
        if bucket in self.denied:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, operation)
        if (bucket, key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, operation)
        return self.objects[(bucket, key)]

    def head_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:  # noqa: N803
        body, kind = self._get(Key, Bucket, "HeadObject")
        return {
            "ContentLength": len(body), "ContentType": kind, "ETag": "e",
            "ChecksumSHA256": hashlib.sha256(body).hexdigest(), "LastModified": datetime.now(timezone.utc),
        }

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        return {**self.head_object(Bucket=Bucket, Key=Key), "Body": io.BytesIO(self._get(Key, Bucket, "GetObject")[0])}

    def put_object(  # noqa: N803
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, IfNoneMatch: str | None = None  # noqa: N803
    ) -> dict[str, Any]:
        if IfNoneMatch and (Bucket, Key) in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[(Bucket, Key)] = (Body, ContentType)
        return {}


@dataclass
class FolderRun:
    """One folder execution. Set the fields, call ``run_script``, then ``finish``."""

    tmp_path: Path
    monkeypatch: pytest.MonkeyPatch
    action: str
    steps: dict[str, str] = field(default_factory=dict)  # shell text per tool command
    deny: str = ""  # names of the files whose transfer is refused, or "all"
    timeout: float | None = None
    attempt: int = 0
    s3: FakeS3 = field(default_factory=FakeS3)
    marker: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    route: str = ""

    def __post_init__(self) -> None:
        self.exec_id = compose_execution_id(RUN_ID, _FOLDER, self.attempt)
        self.keys = build_folder_artifact_keys(repo_name=_REPO, run_id=RUN_ID, folder_path=_FOLDER)
        self.tools = self.tmp_path / "tools"
        self.artifacts = self.tmp_path / "artifacts"
        self.tools.mkdir()
        for name, text in (("curl", _CURL), ("tofu", _TOOL)):
            self.tool(name, text)
        patch = self.monkeypatch
        patch.setattr(script_generator, "_installer_specs", lambda _: [])
        patch.setattr(script_generator, "bin_dir", lambda _: str(self.tools))
        patch.setattr(s3, "s3_client", lambda: self.s3)
        patch.setattr(
            "src.domain.engine.run_artifact_layout.get_run",
            lambda _: {"run_id": RUN_ID, "repo_name": _REPO, "action": self.action, "trigger_id": "trigger-1"},
        )
        for name, value in (("TMP_BUCKET_NAME", "tmp"), ("DONE_BUCKET_NAME", "done"), ("PACKAGE_BUCKET_NAME", "pkg")):
            patch.setenv(name, value)
        self.s3.objects[("pkg", f"{self.exec_id}.zip")] = (b"zip", "application/zip")

    def tool(self, name: str, text: str) -> None:
        (self.tools / name).write_text(text)
        (self.tools / name).chmod(0o755)

    def saved(self, name: str) -> bytes:
        """The stored bytes of one uploaded file."""
        return self.s3.objects[("tmp", text_artifact_keys(self.keys)[name])][0]

    @property
    def mutation(self) -> bool:
        return self.action in {"apply", "destroy"}

    def _environment(self, store: Path) -> dict[str, str]:
        text_keys = text_artifact_keys(self.keys)
        names = artifact_names(self.action, pipeline_plan_focus=True)
        where = {"bucket": "tmp", "repo_name": _REPO, "run_id": RUN_ID, "folder_path": _FOLDER}
        environment = {
            **os.environ, "ARTIFACTS_DIR": str(self.artifacts), "STORE": str(store), "DENY": self.deny,
            "STEPS": str(self.tmp_path / "steps"),
            **{f"ARTIFACT_PUT_URL_{artifact_env_suffix(name)}": _URL + text_keys[name] for name in names},
            "OPENCI_TF_PLAN_EXPIRES_AFTER_DAYS": str(plan_retention_days()),
            "OPENCI_TF_REPO_NAME": _REPO, "OPENCI_TF_RUN_ID": RUN_ID, "OPENCI_TF_PINNED_SHA": _COMMIT,
            "OPENCI_TF_ACCOUNT_ID": _ACCOUNT, "OPENCI_TF_FOLDER": _FOLDER, "OPENCI_TF_ACTION": self.action,
            "OPENCI_TF_TF_RUNTIME": "tofu:1.10.6",
            "PINNED_PLAN_GET_URL": f"{_URL}pinned/plan.tfplan", "OPENCI_TF_PLAN_ARTIFACT_NAME": "plan.tfplan",
            "OPENCI_TF_PINNED_PLAN_SHA256": hashlib.sha256(b"binary-plan").hexdigest(),
        }
        for prefix, uris in (("", expected_plan_artifact_uris(**where)),
                             ("DESTROY_", expected_destroy_plan_artifact_uris(**where))):
            for name, uri, put in (("PLAN", uris.plan, "PLAN_BINARY"), ("PLAN_SHA256", uris.checksum, "PLAN_SHA256"),
                                   ("PLAN_METADATA", uris.metadata, "PLAN_METADATA")):
                environment[f"OPENCI_TF_{prefix}{name}_S3_URI"] = uri
                environment[f"{prefix}{put}_PUT_URL"] = _URL + uri.removeprefix("s3://tmp/")
        return environment

    def run_script(self) -> "FolderRun":
        """Run the script as the engine does, and store its uploads and its result file."""
        store, steps, work = (self.tmp_path / name for name in ("store", "steps", "work"))
        for folder in (store / "pinned", steps, work):
            folder.mkdir(parents=True)
        (store / "pinned/plan.tfplan").write_bytes(b"binary-plan")
        for name, text in self.steps.items():
            (steps / name).write_text(text)
        (work / "openci_tf_run.sh").write_text(
            render(ScriptParams(self.action, "lambda", pipeline_plan_focus=True))
        )
        self.store_marker(self._engine("bash ./openci_tf_run.sh", work, self._environment(store)))
        for path in store.rglob("*"):
            kind = path.with_name(f"{path.name}.type")
            if path.is_file() and kind.exists():
                self.s3.objects[("tmp", str(path.relative_to(store)))] = (path.read_bytes(), kind.read_text())
        return self

    def _engine(self, command: str, work: Path, environment: dict[str, str]) -> dict[str, Any]:
        """Run one command like the engine, which kills the process group at the limit, and return its marker."""
        error = None
        process = subprocess.Popen(
            command, shell=True, cwd=work, env=environment, start_new_session=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        try:
            output, _ = process.communicate(timeout=self.timeout)
            code = process.returncode
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            output, _ = process.communicate()
            code = process.returncode or -9
            error = f"execution timed out at {int(self.timeout or 0)} seconds: deadline passed while running step-0"
        status = "failed" if code else "succeeded"
        return {
            "trigger_id": self.exec_id, "status": status,
            "steps": [{"step_name": "step-0", "status": status, "exit_code": code, "duration_seconds": 1.5,
                       "output": output.decode("utf-8", errors="replace")}],
            **({"error": error} if error else {}),
        }

    def store_marker(self, marker: dict[str, Any]) -> None:
        self.marker = marker
        self.s3.objects[("done", f"{self.exec_id}/done")] = (json.dumps(marker, indent=2).encode(), "binary/octet-stream")

    @property
    def output(self) -> str:
        return self.marker["steps"][0]["output"]

    def _execution(self) -> dict[str, Any]:
        now = time.time()
        plan_metadata = {
            "plan": f"s3://tmp/{self.keys.plan_metadata}", "plan_destroy": f"s3://tmp/{self.keys.destroy_plan_metadata}",
        }
        return {
            "action": self.action, "repo_name": _REPO, "commit_hash": _COMMIT, "rules_commit": None,
            "rules_tree": None, "account_id": _ACCOUNT, "folder": _FOLDER, "run_id": RUN_ID, "step_index": 1,
            "pipeline_plan_focus": not self.mutation, "attempt": self.attempt, "source_plan_run_id": "source-plan",
            "deadline_at": datetime.fromtimestamp(now + 600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "result": {
                "exec_id": self.exec_id, "attempt": self.attempt, "submitted_at": now - 60,
                "submission_status": "accepted", "execution_target": "lambda",
                "plan_metadata_uri": plan_metadata.get(self.action),
            },
        }

    def finish(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Follow the folder state machine from ProbeDone. Return the summary and the registry row."""
        self.state = self._execution()
        try:
            self.route = "probe"
            self.state["probe"] = poll_done.handler(self.state, None)
            if self.state["probe"]["probe_status"] in {"complete", "terminal"}:
                self.route = "collect"
                summary = collect.handler(collect_task_parameters(self.state, mutation=self.mutation), None)
            else:
                summary = self._write_failure()
        except Exception as error:  # noqa: BLE001 - States.ALL catches every error of these two steps
            cause = {"errorMessage": str(error), "errorType": type(error).__name__}
            self.state["error"] = {"Error": type(error).__name__, "Cause": json.dumps(cause)}
            summary = self._write_failure()
        manifest = json.loads(self.s3.objects[("tmp", self.keys.manifest_json)][0])
        validate_manifest_schema(manifest, execution_id=self.exec_id)
        assert manifest.get("failure_reason") == summary.get("error")
        return summary, run_registry.get_folder_record(RUN_ID, _FOLDER)

    def _write_failure(self) -> dict[str, Any]:
        self.route += " failed"
        return write_failure_manifest.handler({"event": self.state, "execution_started_at": None}, None)
