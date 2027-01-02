# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""PR-scoped fifty-folder outer envelopes: escaped config, artifact prefixes, and preflight."""

from __future__ import annotations

import json
import time
from dataclasses import asdict

import pytest

from src.core.errors import ConfigResolutionError
from src.domain.config.folder_config import compact_folder_config_for_outer_state, parse_folder_config
from src.domain.engine.artifact_limits import MAX_OUTER_POST_MAP_STATE_BYTES, STEP_FUNCTIONS_STATE_LIMIT
from src.domain.engine.deployment_buckets import maximum_foundation_bucket_names
from src.domain.engine.execution_id import compose_execution_id as eid
from src.domain.engine.inner_state import serialized_state_bytes
from src.domain.engine.invocation_id import derive_run_id
from src.domain.engine.outer_execution_id import compose_outer_run_id
from src.domain.engine.outer_map_state import (
    apply_map_outcomes_transition,
    build_compact_resolve_result,
    compact_map_item,
    merge_map_item,
    validate_outer_resolve_result,
    _project_production_outcomes,
    _shared_context,
)
from src.domain.engine.run_artifact_layout import build_run_artifact_layout
from src.domain.engine.summary import build_keep_folder_map_outcome
from src.platform.aws import s3
from src.services.resolve import validate_and_resolve
from src.services.run_folder import collect, poll_done
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.folder_script_run import FakeS3
from tests.helpers.inner_run_folder_state import collect_task_parameters
from tests.unit.test_acceptance_v10_outer_aggregate import (
    _handler_event,
    _maximum_folder_config,
    _maximum_outer_folder_yaml,
    _wire_handler,
)
from tests.unit.test_acceptance_v13_outer_aggregate import _fifty_maximum_items

_PR_FOLDER_WIDTH = 192
_PR_REPO = "o" * 39 + "/" + "r" * 100


def _folder_config_with_escaped_extra_flags() -> dict:
    """Stress JSON escaping in fifty replicated folder configs (split extra_flags entry)."""
    broken_flag = "f" * 512
    escaped_yaml = _maximum_outer_folder_yaml().replace(
        broken_flag,
        "-var=a=" + "f" * 505 + "'\n  - '-var=b=" + "z" * 112,
    )
    return compact_folder_config_for_outer_state(asdict(parse_folder_config(escaped_yaml)))


def _github_pr_notification_event(*, repo_name: str, run_id: str, git_url: str) -> dict:
    notify = {"type": "github_pr", "pr_number": 123}
    event = _handler_event()
    event.update(
        run_id=run_id,
        notification_target=notify,
        deadline_at="2099-01-01T00:00:00Z",
        no_op_reason=None,
        pipeline_plan_focus=False,
    )
    event["webhook_info"].update(
        repo_name=repo_name, pr_number=123, notification_target=notify
    )
    event["settings"].update(git_url=git_url)
    return event


def _fifty_pr_scoped_full_items(
    *,
    repo_name: str,
    run_id: str,
    git_url: str,
    folder_width: int,
    attempt: int,
) -> list[dict]:
    folder_config = _folder_config_with_escaped_extra_flags()
    items = _fifty_maximum_items()
    for index, item in enumerate(items):
        folder = "f" * (folder_width - 3) + f"{index:03d}"
        item.update(
            folder_config=folder_config,
            budget=440,
            folder=folder,
            step_index=0,
            run_id=run_id,
            attempt=attempt,
            execution_id=eid(run_id, folder, attempt),
            pipeline_plan_focus=False,
            repo_name=repo_name,
            git_url=git_url,
        )
    return items


def _maximum_pr_github_envelope(*, attempt: int = 0) -> tuple[dict, list[dict], dict]:
    run_id = compose_outer_run_id(_PR_REPO, "plan", epoch_ms=1_800_000_000_000)
    git_url = f"https://github.com/{_PR_REPO}.git"
    event = _github_pr_notification_event(
        repo_name=_PR_REPO, run_id=run_id, git_url=git_url
    )
    items = _fifty_pr_scoped_full_items(
        repo_name=_PR_REPO,
        run_id=run_id,
        git_url=git_url,
        folder_width=_PR_FOLDER_WIDTH,
        attempt=attempt,
    )
    event["folders"] = [item["folder"] for item in items]
    map_shared = _shared_context(items)
    compact_items = [compact_map_item(item) for item in items]
    resolved = {
        **event,
        "run_id": run_id,
        "map_shared": map_shared,
        "map_items": compact_items,
        "step_index": 0,
        "step_count": 0,
        "outcomes": [],
        "skipped": [],
        "steps": [],
    }
    return event, items, resolved


def test_fifty_folder_pr_success_outcomes_fit_post_map_budget():
    """Fifty maximum PR-scoped successes must not be blocked when only success outcomes apply."""
    _event, _items, resolved = _maximum_pr_github_envelope()
    success_outcomes = _project_production_outcomes(
        resolved["map_items"],
        shape="success",
        map_shared=resolved["map_shared"],
        outer_state=resolved,
    )
    post_map = apply_map_outcomes_transition(resolved, success_outcomes)
    size = serialized_state_bytes(post_map)
    assert size <= MAX_OUTER_POST_MAP_STATE_BYTES
    assert size < STEP_FUNCTIONS_STATE_LIMIT


def test_validate_resolve_rejects_before_map_when_pr_failure_post_map_exceeds_budget():
    """ValidateAndResolve preflight must reject PR failure envelopes that overflow post-map."""
    event, items, resolved = _maximum_pr_github_envelope()
    failure_outcomes = _project_production_outcomes(
        resolved["map_items"],
        shape="failure",
        map_shared=resolved["map_shared"],
        outer_state=resolved,
    )
    oversize = serialized_state_bytes({**resolved, "outcomes": failure_outcomes})
    assert oversize > MAX_OUTER_POST_MAP_STATE_BYTES
    assert oversize > STEP_FUNCTIONS_STATE_LIMIT - 1_044

    with pytest.raises(ConfigResolutionError) as caught:
        apply_map_outcomes_transition(resolved, failure_outcomes)
    assert "post-map" in str(caught.value)

    with pytest.raises(ConfigResolutionError) as caught:
        validate_outer_resolve_result(resolved)
    assert "post-map" in str(caught.value)

    with pytest.raises(ConfigResolutionError) as caught:
        build_compact_resolve_result(event, run_id=resolved["run_id"], full_items=items, skipped=[])
    assert "post-map" in str(caught.value)


def test_credential_retry_attempt_one_keeps_pr_failure_preflight_rejection():
    """Allowed child retry (attempt one) must use the same PR artifact layout in preflight."""
    event, items, resolved = _maximum_pr_github_envelope(attempt=1)
    failure_outcomes = _project_production_outcomes(
        resolved["map_items"],
        shape="failure",
        map_shared=resolved["map_shared"],
        outer_state=resolved,
    )
    assert serialized_state_bytes({**resolved, "outcomes": failure_outcomes}) > MAX_OUTER_POST_MAP_STATE_BYTES
    with pytest.raises(ConfigResolutionError, match="post-map"):
        build_compact_resolve_result(event, run_id=resolved["run_id"], full_items=items, skipped=[])

def _projected_prefix(*, run_id: str | None, notification_target: dict) -> tuple[str, str]:
    """Resolve one plan folder and return its run ID and the artifact prefix that preflight sized."""
    event = _handler_event()
    event["webhook_info"].update(repo_name=_PR_REPO, pr_number=123, comment_id=7)
    event["notification_target"] = notification_target
    run_id = run_id or derive_run_id(event["webhook_info"])
    item = _fifty_pr_scoped_full_items(
        repo_name=_PR_REPO, run_id=run_id, git_url="https://github.com/o/r.git", folder_width=20, attempt=0
    )[0]
    resolved = build_compact_resolve_result(event, run_id=run_id, full_items=[item], skipped=[])
    outcome = _project_production_outcomes(
        resolved["map_items"], shape="failure", map_shared=resolved["map_shared"], outer_state=resolved
    )[0]
    output = outcome["output"]
    prefix = output["pointers"]["artifacts_prefix"]
    assert output["manifest_s3_uri"] == f"{prefix}manifest.json"
    assert output["pointers"]["plan_metadata"] == f"{prefix}tf/plan-metadata.json"
    return run_id, prefix.split("/", 3)[3]


def test_preflight_accepts_a_run_id_derived_from_the_webhook():
    """A derived run ID has no pull request prefix, so its files use the run prefix."""
    run_id, prefix = _projected_prefix(
        run_id=None, notification_target={"type": "github_pr", "pr_number": 123}
    )
    assert prefix.startswith(f"openci-tf/{_PR_REPO}/{run_id}/")


@pytest.mark.parametrize("run_id", [compose_outer_run_id(_PR_REPO, "plan", epoch_ms=1_800_000_000_000), "a" * 32])
def test_preflight_sizes_pull_request_files_under_the_pull_request_prefix(run_id: str):
    _, prefix = _projected_prefix(
        run_id=run_id, notification_target={"type": "github_pr", "pr_number": 123}
    )
    assert prefix.startswith(f"openci-tf/{_PR_REPO}/pr-123/executions/{run_id}/plan/")


def test_preflight_sizes_registry_files_under_the_run_prefix():
    """The notification target alone selects the prefix, as it does when the files are written."""
    run_id = compose_outer_run_id(_PR_REPO, "plan", epoch_ms=1_800_000_000_000)
    _, prefix = _projected_prefix(run_id=run_id, notification_target={"type": "registry"})
    assert prefix.startswith(f"openci-tf/{_PR_REPO}/{run_id}/")


_EPOCH_RUN_ID = compose_outer_run_id(_PR_REPO, "plan", epoch_ms=1_800_000_000_000)
_PR_TARGET = {"type": "github_pr", "pr_number": 123}
# The last one is an old derived ID, which keeps its files under the run prefix.
_RUNS = [(_EPOCH_RUN_ID, 123), ("a" * 32, 123), ("trigger-123-c7", None)]


def _resolve_fifty(monkeypatch, *, action: str, run_id: str, pad: int = 0) -> dict:
    """Resolve fifty folders with the real handler. ``pad`` adds bytes to the state only."""
    folders = ["f" * 177 + f"{index:03d}" for index in range(50)]
    _wire_handler(monkeypatch, folders=folders, config=_maximum_folder_config())
    event = _handler_event()
    event.update(action=action, run_id=run_id, notification_target=_PR_TARGET)
    event["webhook_info"].update(repo_name=_PR_REPO, pr_number=123, comment_body="c" * pad)
    return validate_and_resolve.handler(event, None)


def _returned(monkeypatch, resolved: dict, pr_number: int | None) -> list[dict]:
    """Return what the Map keeps when the second attempt of every folder fails on an expired token."""
    buckets, store = maximum_foundation_bucket_names(), FakeS3()
    for name, bucket in buckets.items():
        monkeypatch.setenv(f"{name.upper()}_BUCKET_NAME", bucket)
    monkeypatch.setattr(s3, "s3_client", lambda: store)
    monkeypatch.setattr(
        collect, "resolve_run_artifact_layout", lambda **run: build_run_artifact_layout(**run, pr_number=pr_number)
    )
    outcomes = []
    for item in resolved["map_items"]:
        state = merge_map_item(resolved["map_shared"], item)
        exec_id = eid(state["run_id"], state["folder"], 1)
        output = 'Error: reading "state": ' + "x" * 400 + "\n\nExpiredToken: the token is too old\n"
        step = {"step_name": "step-0", "status": "failed", "exit_code": 1, "duration_seconds": 1.0, "output": output}
        marker = {"trigger_id": exec_id, "status": "failed", "steps": [step]}
        store.objects[(buckets["done"], f"{exec_id}/done")] = (json.dumps(marker).encode(), "application/json")
        store.objects[(buckets["package"], f"{exec_id}.zip")] = (b"zip", "application/zip")
        layout = build_run_artifact_layout(
            repo_name=_PR_REPO, run_id=state["run_id"], folder_path=state["folder"],
            action=state["action"], pr_number=pr_number,
        )
        metadata = {
            "plan": layout.folder_keys.plan_metadata,
            "report": layout.folder_keys.plan_metadata,
            "plan_destroy": layout.folder_keys.destroy_plan_metadata,
        }.get(state["action"])
        state["result"] = {
            "exec_id": exec_id, "attempt": 1, "submitted_at": time.time() - 60, "execution_target": "lambda",
            "plan_metadata_uri": f"s3://{buckets['tmp']}/{metadata}" if metadata else "",
        }
        state["probe"] = poll_done.handler(state, None)
        output = collect.handler(collect_task_parameters(state, mutation=False), None)
        outcomes.append(
            build_keep_folder_map_outcome(
                {**state, "child_execution": {"Output": output}},
                submission_lookup=lambda *_: None, attempt_lookup=lambda *_: None, manifest_lookup=lambda *_: None,
            )
        )
    return outcomes


def _projected_failures(resolved: dict) -> list[dict]:
    return _project_production_outcomes(
        resolved["map_items"], shape="failure", map_shared=resolved["map_shared"], outer_state=resolved
    )


@pytest.mark.parametrize(("run_id", "pr_number"), _RUNS)
@pytest.mark.parametrize("action", ["plan", "report", "plan_destroy"])
def test_preflight_projects_the_result_that_an_expired_plan_returns(monkeypatch, action, run_id, pr_number):
    resolved = _resolve_fifty(monkeypatch, action=action, run_id=run_id)
    for projected, returned in zip(
        _projected_failures(resolved), _returned(monkeypatch, resolved, pr_number), strict=True
    ):
        assert returned["output"]["credential_expired"] is True
        for link in ("artifacts_prefix", "plan_metadata"):
            assert projected["output"]["pointers"][link] == returned["output"]["pointers"][link]
        assert projected["output"].keys() == returned["output"].keys()
        # The two escaped quotes of the error. The headroom over the post-map budget holds them.
        assert serialized_state_bytes(returned) - serialized_state_bytes(projected) == 2


@pytest.mark.parametrize(("run_id", "pr_number"), _RUNS)
@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_fifty_expired_plans_fit_or_are_rejected_before_they_start(monkeypatch, action, run_id, pr_number):
    resolved = _resolve_fifty(monkeypatch, action=action, run_id=run_id)
    returned = serialized_state_bytes({**resolved, "outcomes": _returned(monkeypatch, resolved, pr_number)})
    over = STEP_FUNCTIONS_STATE_LIMIT + 1 - returned
    with pytest.raises(ConfigResolutionError, match="post-map"):
        _resolve_fifty(monkeypatch, action=action, run_id=run_id, pad=over)

    projected = serialized_state_bytes({**resolved, "outcomes": _projected_failures(resolved)})
    room = MAX_OUTER_POST_MAP_STATE_BYTES - projected
    assert len(_resolve_fifty(monkeypatch, action=action, run_id=run_id, pad=room)["map_items"]) == 50
    assert returned + room <= STEP_FUNCTIONS_STATE_LIMIT
    with pytest.raises(ConfigResolutionError, match="post-map"):
        _resolve_fifty(monkeypatch, action=action, run_id=run_id, pad=room + 1)


def test_an_expired_drift_check_is_smaller_than_its_projection(monkeypatch):
    """A drift result has the mark but no link to plan metadata, which is longer."""
    resolved = _resolve_fifty(monkeypatch, action="drift", run_id=_EPOCH_RUN_ID)
    returned = _returned(monkeypatch, resolved, 123)
    assert all(outcome["output"]["credential_expired"] is True for outcome in returned)
    assert serialized_state_bytes(returned) < serialized_state_bytes(_projected_failures(resolved))


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_an_expired_mutation_is_not_projected(monkeypatch, action):
    """The first folder that fails stops the loop, so fifty of these results never come back."""
    resolved = {**_resolve_fifty(monkeypatch, action="plan", run_id=_EPOCH_RUN_ID), "action": action}
    assert all("credential_expired" not in outcome["output"] for outcome in _projected_failures(resolved))


def test_every_folder_that_can_start_has_a_step_index(monkeypatch):
    """The Map reads the step index of each item, so an item without one returns no result."""
    selector = render_read_outer_definition()["States"]["RunFoldersTogether"]["ItemSelector"]
    assert selector["step_index.$"] == "$$.Map.Item.Value.step_index"
    resolved = _resolve_fifty(monkeypatch, action="plan", run_id=_EPOCH_RUN_ID)
    assert all(type(item["step_index"]) is int for item in resolved["map_items"])
