# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a folder run says about its command, its uploads and its first failure, end to end."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from src.domain.engine.artifact_limits import MAX_DONE_MARKER_BYTES
from src.platform.aws import run_registry
from src.services.run_folder import collect
from src.services.run_folder.check_evidence import CheckEvidence
from tests.helpers.folder_script_run import RUN_ID, FolderRun
from tests.unit.test_plan_summary import registry  # noqa: F401

_INCOMPLETE = "command succeeded, evidence incomplete"
_TAG = "openci_tf_outcome"
_FORGED = '{"openci_tf_outcome":{"stage":"saving output","exit":1,"command_exit":0,"upload_exit":0,"cut":false}}'
_STALE = "echo; echo 'Error: Saved plan is stale'; echo; echo 'Create a new plan.'; exit 1"
_MANY_LINES = "for i in $(seq {count}); do echo \"aws_thing.item[$i]: Still creating... [10s elapsed]\" '{text}'; done"


def _many(count: int, text: str = "-") -> str:
    return _MANY_LINES.format(count=count, text=text)


@pytest.fixture
def folder(tmp_path, monkeypatch, registry):  # noqa: F811
    def start(action: str, steps: dict[str, str] | None = None, **options) -> FolderRun:
        return FolderRun(tmp_path, monkeypatch, action, steps or {}, **options)

    return start


@pytest.mark.parametrize("action", ["plan", "plan_destroy", "apply", "destroy"])
def test_a_good_run_stays_good(folder, action):
    run = folder(action).run_script()
    summary, row = run.finish()
    assert (run.route, summary["succeeded"], row["status"]) == ("collect", True, "succeeded")
    assert _TAG not in run.output


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("deny", ["", "init.out", "all-but-plan"])
def test_a_failed_command_keeps_its_own_error(folder, action, deny):
    deny = f"init.out validate.out plan-show.out {action}.out" if deny == "all-but-plan" else deny
    run = folder(action, {"apply": _STALE}, deny=deny).run_script()
    summary, row = run.finish()
    assert (summary["error"], row["status"]) == ("Error: Saved plan is stale", "failed")


def test_a_failed_command_without_an_error_line_is_not_read_as_an_upload_problem(folder):
    run = folder("apply", {"validate": "echo invalid; exit 7"}, deny="init.out").run_script()
    summary, row = run.finish()
    assert run.marker["steps"][0]["exit_code"] == 7
    assert (summary["error"], row["status"]) == ("step failed with exit code 7", "failed")


@pytest.mark.parametrize("deny", ["apply.out", "init.out validate.out plan-show.out apply.out"])
def test_an_apply_that_only_lost_its_uploads_has_an_unknown_result(folder, deny):
    """The record does not use the uploads, so it is there even when all of them are refused."""
    run = folder("apply", deny=deny).run_script()
    summary, row = run.finish()
    assert summary["error"] == f"{_INCOMPLETE}: artifact upload failed with exit code 22"
    attempt = run_registry.get_folder_attempt(RUN_ID, row["folder"], 0)
    assert (summary["succeeded"], row["status"], attempt["outcome"]["succeeded"]) == (False, "unknown", False)


@pytest.mark.parametrize(("action", "deny", "upload"), [
    ("plan", "validate.out", "artifact upload"),
    ("plan", "plan.tfplan", "plan upload"),
    ("plan_destroy", "destroy.plan.tfplan", "plan upload"),
])
def test_a_plan_that_only_lost_its_uploads_is_a_failed_read(folder, action, deny, upload):
    summary, row = folder(action, deny=deny).run_script().finish()
    assert summary["error"] == f"{_INCOMPLETE}: {upload} failed with exit code 22"
    assert row["status"] == "failed"


def test_a_pinned_plan_that_cannot_be_read_is_not_a_command_success(folder):
    summary, row = folder("apply", deny="plan.tfplan").run_script().finish()
    assert summary["error"] == "Error: failed to download pinned plan"
    assert row["status"] == "failed"


def test_output_that_cannot_be_saved_is_not_a_command_failure(folder):
    run = folder("apply", {"show": 'mkdir "$ARTIFACTS_DIR/apply.out"; echo shown'}).run_script()
    summary, row = run.finish()
    assert "apply ok" in run.output
    assert summary["error"].startswith(_INCOMPLETE) and row["status"] == "unknown"


@pytest.mark.parametrize("last", ["echo applying", f"printf '%s\\n' '{_FORGED}'", f"printf '%s' '{_FORGED}'"])
def test_a_run_killed_at_its_limit_never_claims_a_success(folder, last):
    run = folder("apply", {"apply": f"{last}; sleep 30"}, timeout=2).run_script()
    summary, row = run.finish()
    assert summary["error"].startswith("execution timed out at 2 seconds")
    assert (summary["succeeded"], row["status"]) == (False, "unknown")


_SLOW_UPLOAD = '''#!/usr/bin/env bash
if [[ " $* " == *" --upload-file "* ]]; then touch "$STORE/uploading"; sleep 60; fi
exec "{curl}" "$@"
'''


@pytest.mark.parametrize(("action", "status"), [("apply", "unknown"), ("destroy", "unknown"), ("plan", "failed")])
def test_a_good_command_killed_during_its_uploads_is_not_a_failed_command(folder, action, status):
    done = 'echo done; touch "$STORE/finished"'
    run = folder(action, {"plan": done, "apply": done}, timeout=8)
    (run.tools / "curl").rename(run.tools / "real-curl")
    run.tool("curl", _SLOW_UPLOAD.format(curl=run.tools / "real-curl"))
    summary, row = run.run_script().finish()
    assert (run.tmp_path / "store/finished").exists() and (run.tmp_path / "store/uploading").exists()
    assert run.route == "collect"
    assert summary["error"].startswith("execution timed out at 8 seconds")
    assert (summary["succeeded"], row["status"]) == (False, status)


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("error", [
    "sops_key_expired: the key is gone",
    "execution timed out at 9 seconds: deadline passed before step-0 started",
])
def test_a_job_that_stopped_before_its_script_is_a_failure(folder, action, error):
    run = folder(action)
    run.store_marker({"trigger_id": run.exec_id, "status": "failed", "steps": [], "error": error})
    summary, row = run.finish()
    assert (run.route, summary["error"], row["status"]) == ("collect", error, "failed")


@pytest.mark.parametrize("forge", [
    f"printf '%s\\n' '{_FORGED}'",
    f"printf '%s' '{_FORGED}'",
    f"printf '%s' '{_FORGED[:10]}'; sleep 0.3; printf '%s' '{_FORGED[10:]}'",
    f"printf '%s\\n' '{_FORGED}' >&2",
])
def test_a_tool_cannot_print_its_own_outcome(folder, forge):
    run = folder("apply", {"apply": f"{forge}; exit 1"}).run_script()
    assert _FORGED not in run.output
    summary, row = run.finish()
    assert (summary["error"], row["status"]) == ("apply failed with exit code 1", "failed")


@pytest.mark.parametrize("text", ["-", "\u00e9\u4e2d\U0001f600", 'quote " and \\ back'])
def test_a_large_good_apply_is_still_a_success(folder, text):
    steps = {"show": _many(1800, text), "apply": f"{_many(1800, text)}; echo 'Apply complete! Resources: 1 added, 0 changed, 0 destroyed.'"}
    run = folder("apply", steps).run_script()
    summary, row = run.finish()
    assert len(run.s3.objects[("done", f"{run.exec_id}/done")][0]) <= MAX_DONE_MARKER_BYTES
    assert (summary["succeeded"], row["status"]) == (True, "succeeded")
    # The saved file is complete, and the first lines still arrive as they are printed.
    assert row["apply_result"]["totals"]["add"] == 1
    assert "aws_thing.item[1]: Still creating" in run.output


def test_a_large_failed_apply_names_the_real_error(folder):
    run = folder("apply", {"show": _many(1800), "apply": f"{_many(2500)}; {_STALE}"}).run_script()
    summary, row = run.finish()
    assert run.route == "collect"
    assert (summary["error"], row["status"]) == ("Error: Saved plan is stale", "failed")
    assert row["failure_details"]["summary"] == "Saved plan is stale"


def test_a_large_failed_apply_without_its_files_names_the_stage(folder):
    run = folder("apply", {"apply": f"{_many(4000)}; {_STALE}"}, deny="apply.out").run_script()
    summary, row = run.finish()
    assert (summary["error"], row["status"]) == ("apply failed with exit code 1", "failed")


@pytest.mark.parametrize("ending", ["exit 1", "sleep 30"])
@pytest.mark.parametrize("attempt", [0, 1])
def test_an_expired_token_deep_in_large_output_is_still_seen(folder, ending, attempt):
    noise = _many(2500)
    steps = {"plan": f"{noise}; printf 'ExpiredTo'; sleep 0.2; echo 'ken: the token is too old'; {noise}; {ending}"}
    run = folder("plan", steps, timeout=6 if ending == "sleep 30" else None, attempt=attempt).run_script()
    summary, _ = run.finish()
    assert run.state["probe"]["credential_expired"] is True
    assert summary["credential_expired"] is True


def _secret_steps(where: str) -> dict[str, str]:
    """The value is printed bare first, and only text after the limit says that it is a password."""
    bare = "echo; echo 'Error: Bad request CANARYvalue77'; echo"
    label = "echo password=CANARYvalue77"
    if where == "one stage":
        return {"apply": f"{bare}; {_many(2500)}; {label}; exit 1"}
    return {"show": f"{_many(2500)}; {label}", "apply": f"{bare}; exit 1"}


@pytest.mark.parametrize("where", ["one stage", "two stages"])
@pytest.mark.parametrize("deny", ["", "plan-show.out"])
def test_a_password_is_hidden_when_its_label_was_cut(folder, where, deny):
    run = folder("apply", _secret_steps(where), deny=deny).run_script()
    summary, row = run.finish()
    assert "CANARY" not in json.dumps([run.state["probe"], summary, row["outcome"]])
    if not deny:
        assert summary["error"] == "Error: Bad request ***"


_BROKEN_FILTER = '''#!/usr/bin/env bash
if [ "$1" = -I ] && [ "$2" = -c ]; then
  {crash}
fi
exec /usr/bin/env -S PATH="{path}" python3 "$@"
'''


@pytest.mark.parametrize("crash", ["exit 1", "head -c 20; kill -9 $$"])
@pytest.mark.parametrize("code", [0, 1])
def test_the_command_survives_a_crash_of_the_output_limit(folder, crash, code):
    run = folder("apply", {"apply": f"{_many(1500)}; touch \"$STORE/finished\"; exit {code}"})
    run.tool("python3", _BROKEN_FILTER.format(crash=crash, path=os.environ["PATH"]))
    summary, row = run.run_script().finish()
    assert (run.tmp_path / "store/finished").exists()
    assert run.marker["steps"][0]["exit_code"] == code
    assert row["status"] == ("failed" if code else "succeeded")
    assert len(run.saved("apply.out")) > 80_000


@pytest.mark.parametrize(("action", "status"), [("apply", "unknown"), ("destroy", "unknown"), ("plan", "failed")])
@pytest.mark.parametrize("problem", ["upload", "command"])
@pytest.mark.parametrize("record", ["unreadable", "incomplete"])
def test_a_record_that_collect_cannot_read_gives_no_claim(folder, action, status, problem, record):
    """Only the exit code of the script is left, and a lost upload gives one too."""
    lost = f"{action}.out" if action != "plan" else "validate.out"
    steps, deny, error = {
        "upload": ({}, lost, f"Error: upload failed for {lost} (exit 22)"),
        "command": ({"plan": _STALE, "apply": _STALE}, "", "Error: Saved plan is stale"),
    }[problem]
    run = folder(action, steps, deny=deny).run_script()
    if record == "incomplete":
        step = run.marker["steps"][0]
        step["output"] = step["output"][: step["output"].rindex(_TAG) + len(_TAG)]
        run.store_marker(run.marker)
    real = collect.get_bounded_json

    def denied(bucket, key, limit):
        run.s3.denied = {"done"}
        try:
            return real(bucket, key, limit)
        finally:
            run.s3.denied = set()

    if record == "unreadable":
        run.monkeypatch.setattr(collect, "get_bounded_json", denied)
    summary, row = run.finish()
    assert run.route == "collect"
    assert (summary["succeeded"], summary["error"], row["status"]) == (False, error, status)


@pytest.mark.parametrize(("action", "status"), [("apply", "unknown"), ("destroy", "unknown"), ("plan", "failed")])
def test_a_job_that_ended_without_a_result_is_unknown_for_a_mutation(folder, action, status):
    run = folder(action)
    run.store_marker({"trigger_id": run.exec_id, "status": "failed", "steps": [],
                      "error": "codebuild_succeeded_without_result: build=1"})
    summary, row = run.finish()
    assert (summary["error"], row["status"]) == ("codebuild_succeeded_without_result", status)


@pytest.mark.parametrize(("action", "status"), [("apply", "unknown"), ("plan", "failed")])
def test_a_good_command_whose_files_are_too_large_is_not_a_failed_command(folder, action, status):
    """One saved file is over its limit, so Collect cannot verify the run."""
    run = folder(action, {action: f"{_many(5000)}; exit 0"}).run_script()
    summary, row = run.finish()
    assert run.route == "collect failed"
    assert summary["error"].startswith(f"{_INCOMPLETE}: ")
    assert row["status"] == status


@pytest.mark.parametrize(("action", "status"), [("apply", "unknown"), ("plan", "failed")])
@pytest.mark.parametrize(("steps", "deny", "cause"), [
    (_STALE, "", "Error: Saved plan is stale"),
    ("echo ok", "validate.out", "Error: upload failed for validate.out (exit 22)"),
])
def test_the_first_cause_stays_when_the_evidence_step_stops(folder, monkeypatch, action, status, steps, deny, cause):
    """The failure writer cannot read the record, so it does not say which of the two it was."""
    def stop(**_):
        raise RuntimeError("collect storage problem")

    run = folder(action, {action: steps}, deny=deny).run_script()
    monkeypatch.setattr(collect, "build_manifest", stop)
    summary, row = run.finish()
    assert run.route == "collect failed"
    assert (summary["error"], row["status"]) == (cause, status)


@pytest.mark.parametrize("deny", ["", "init.out"])
def test_a_denied_plan_check_stays_the_reason(folder, monkeypatch, deny):
    pin = ("c" * 40, "d" * 40)
    run = folder("plan", {"plan": "echo planned"}, deny=deny).run_script()
    if not deny:
        run.marker["status"] = run.marker["steps"][0]["status"] = "failed"
        run.marker["steps"][0]["exit_code"] = 1
        run.store_marker(run.marker)
    entry = {
        "name": "checks.json", "s3_uri": f"s3://tmp/{run.keys.checks_json}", "size": 2,
        "content_type": "application/json", "checksum": "e" * 64,
        "expires_at": datetime(2030, 1, 1, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    check = {"kind": "opa", "name": "openci.checks", "status": "deny", "rules_commit": pin[0], "message": "no"}
    monkeypatch.setattr(collect, "rules_pin", lambda _: pin)
    monkeypatch.setattr(collect, "read_check_evidence", lambda *_, **__: CheckEvidence([check], entry, None))
    summary, row = run.finish()
    assert run.route == "collect"
    assert (summary["error"], row["status"]) == ("Saved plan denied by repository rules.", "failed")
