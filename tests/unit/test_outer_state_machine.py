# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 2 orchestration safety and rendered-definition coverage."""
import re
from pathlib import Path

import pytest

from src.core.models import FolderConfig
from src.domain.cmd_builder.cmd_resolver import resolve_commands
from src.domain.engine.execution_id import compose_execution_id
from src.services.render import handler as render_handler
from tests.helpers.asl_reachability import (
    _extract_balanced_block,
    render_mutation_outer_definition,
    render_read_outer_definition,
)

_RUN = "1787000000000.abc12345"
_EXECUTION = compose_execution_id(_RUN, "infra/a", 0)
SOURCE = Path("infra/deploy/modules/openci_tf/step_function_outer_locals.tf").read_text()
READ_OUTER_TF = Path("infra/deploy/modules/openci_tf/step_function.tf").read_text()
DELIVERY_TF = Path("infra/deploy/modules/openci_tf/step_function_github_pr_delivery.tf").read_text()
RUN_FOLDER_SOURCE = Path("infra/deploy/modules/run_folder/step_function.tf").read_text()
EXECUTION_EVENTS_SOURCE = Path("infra/deploy/modules/openci_tf/execution_events.tf").read_text()


def _state_block(source: str, name: str) -> str:
    for prefix, suffix in (("      ", "\n      }"), ("    ", "\n    }"), ("  ", "\n  }")):
        marker = f"{prefix}{name} = {{"
        if marker in source:
            return source.split(marker, 1)[1].split(suffix, 1)[0]
    raise KeyError(name)


def test_outer_definition_has_safe_and_intent_lanes():
    for verb in ("plan", "plan_destroy", "drift", "report"):
        assert verb in SOURCE
    assert 'resource "aws_sfn_state_machine" "read_outer"' in READ_OUTER_TF
    assert 'resource "aws_sfn_state_machine" "intent_request"' in READ_OUTER_TF
    assert "PreparePipelineIntent" not in SOURCE
    assert "pipeline_mutation_plan_first" not in SOURCE
    assert "CreateApplyIntent" not in SOURCE
    assert "CreateDestroyIntent" not in SOURCE
    assert "IntentFailed" in SOURCE
    assert "defer_github_publication = true" in SOURCE
    assert "StartCommentDelivery" in SOURCE
    assert "publish_pending_github_pr = true" in DELIVERY_TF
    assert "MaxConcurrency = var.run_folder_max_concurrency" in SOURCE
    MUTATION_OUTER = Path("infra/deploy/modules/openci_tf/step_function_mutation_outer.tf").read_text()
    assert "MaxConcurrency = 1" in MUTATION_OUTER
    assert "states:startExecution.sync:2" in SOURCE
    assert "KeepFolderResult" in SOURCE
    assert 'ErrorEquals = ["States.ALL"]' in SOURCE
    assert 'normalize_folder_outcome = true' in SOURCE
    assert "RouteChildOutcome" not in SOURCE
    assert "MergeFolderOutcome" not in SOURCE
    assert "NormalizeMalformedChildOutcome" not in SOURCE
    assert "States.StringToJson($.Output)" not in SOURCE
    assert '"account_id.$"' in SOURCE and "$$.Map.Item.Value.account_id" in SOURCE
    assert '"folder.$"' in SOURCE and "$$.Map.Item.Value.folder" in SOURCE
    assert '"account_id.$" = "$.Input.account_id"' not in SOURCE


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_mutation_item_selectors_forward_pipeline_step_index(action):
    loop = render_mutation_outer_definition(f"openci_tf_{action}")["States"][f"{action.title()}FoldersInOrder"]
    assert loop["ItemSelector"]["step_index.$"] == "$.step_index"


def test_run_folders_item_selector_forwards_map_item_step_index():
    block = _state_block(SOURCE, "RunFoldersTogether")
    assert '"step_index.$"                 = "$$.Map.Item.Value.step_index"' in block
    assert '"step_index.$"                 = "$.step_index"' not in block


def test_a_run_without_folders_is_saved_like_every_other_run():
    states = render_read_outer_definition()["States"]
    assert states["ResolveFoldersAndLock"]["Next"] == "ShowProgressComment"
    assert states["AnyFoldersToRun"]["Default"] == "SaveResultAndUnlock"
    assert states["SaveResultAndUnlock"]["Parameters"]["no_op_reason.$"] == "$.no_op_reason"


def test_uncatchable_outer_failures_have_registry_finalization_backstop():
    for terminal_status in ("FAILED", "TIMED_OUT", "ABORTED"):
        assert f'"{terminal_status}"' in EXECUTION_EVENTS_SOURCE
    assert "aws_sfn_state_machine.read_outer" in EXECUTION_EVENTS_SOURCE
    assert "aws_sfn_state_machine.intent_request" in EXECUTION_EVENTS_SOURCE
    assert 'aws_lambda_function.functions["finalize-run"].arn' in EXECUTION_EVENTS_SOURCE
    assert 'principal     = "events.amazonaws.com"' in EXECUTION_EVENTS_SOURCE


def test_normalize_states_retry_lambda_service_errors():
    """One Lambda service error must not fail the whole Map or lose the config error."""
    states = render_read_outer_definition()["States"]
    iterator = states["RunFoldersTogether"]["Iterator"]["States"]
    for state in (states["KeepConfigError"], iterator["KeepFolderResult"]):
        assert state["Retry"] == [
            {
                "ErrorEquals": [
                    "Lambda.ServiceException",
                    "Lambda.AWSLambdaException",
                    "Lambda.SdkClientException",
                    "Lambda.TooManyRequestsException",
                ],
                "IntervalSeconds": 1,
                "MaxAttempts": 3,
                "BackoffRate": 2,
            }
        ]


@pytest.mark.parametrize(
    ("definition_loader", "map_state", "normalize_state"),
    [
        (render_read_outer_definition, "RunFoldersTogether", "KeepFolderResult"),
        (
            lambda: render_mutation_outer_definition("openci_tf_apply"),
            "ApplyFoldersInOrder",
            "KeepFolderResult",
        ),
        (
            lambda: render_mutation_outer_definition("openci_tf_destroy"),
            "DestroyFoldersInOrder",
            "KeepFolderResult",
        ),
    ],
    ids=["pipeline-plan", "apply", "destroy"],
)
def test_pipeline_and_mutation_normalize_states_retry_lambda_service_errors(
    definition_loader, map_state, normalize_state
):
    """One Lambda service error must not fail the whole Map after the folder already ran."""
    states = definition_loader()["States"]
    state = states[map_state]["Iterator"]["States"][normalize_state]
    assert state["Retry"] == [
        {
            "ErrorEquals": [
                "Lambda.ServiceException",
                "Lambda.AWSLambdaException",
                "Lambda.SdkClientException",
                "Lambda.TooManyRequestsException",
            ],
            "IntervalSeconds": 1,
            "MaxAttempts": 3,
            "BackoffRate": 2,
        }
    ]


@pytest.mark.parametrize("action", ["apply", "destroy", "plan_destroy"])
def test_mutation_actions_resolve_to_commands(action):
    resolved = resolve_commands(action, FolderConfig(account_alias="target", apply=True, destroy=True))
    assert resolved.verb == action


def test_every_boolean_choice_variable_is_presence_guarded():
    """States.Runtime protection: a Choice BooleanEquals on an optional field
    must be paired with an IsPresent guard in the same And block (live failure
    4f1e7077: '$.intent_create' referenced an invalid value)."""
    import re

    for match in re.finditer(r'\{ Variable = "(\$\.[A-Za-z_.]+)", BooleanEquals', SOURCE):
        variable = match.group(1)
        if variable == "$.action":
            continue
        window = SOURCE[max(0, match.start() - 400): match.start()]
        assert (
            f'Variable = "{variable}", IsPresent = true' in window
        ), f"BooleanEquals on {variable} lacks a preceding IsPresent guard"


@pytest.mark.parametrize(
    ("child_execution", "expected"),
    [
        (
            {"Output": {"exec_id": _EXECUTION, "succeeded": True}},
            {
                "folder": "infra/a",
                "account_id": "123456789012",
                "execution_id": _EXECUTION,
                "output": {"exec_id": _EXECUTION, "succeeded": True},
            },
        ),
        (
            {"Output": {"succeeded": True}},
            {
                "folder": "infra/a",
                "account_id": "123456789012",
                "execution_id": _EXECUTION,
                "attempt": 0,
                "status": "infrastructure_error",
                "succeeded": False,
                "error": "child execution identity mismatch",
            },
        ),
        (
            None,
            {
                "folder": "infra/a",
                "account_id": "123456789012",
                "execution_id": _EXECUTION,
                "attempt": 0,
                "status": "infrastructure_error",
                "succeeded": False,
                "error": "nested execution failed",
            },
        ),
    ],
)
def test_render_consumer_normalizes_child_execution_envelopes(child_execution, expected):
    state = {
        "folder": "infra/a",
        "account_id": "123456789012",
        "run_id": _RUN,
        "action": "plan",
        "execution_id": _EXECUTION,
        "attempt": 0,
    }
    if child_execution is not None:
        state["child_execution"] = child_execution
    assert render_handler.handler(
        {"normalize_folder_outcome": True, "state": state}, object()
    ) == expected


def _render_pr_state_input_keys() -> set[str]:
    marker = "outer_render_pr_parameters = {"
    start = SOURCE.index(marker) + len(marker) - 1
    parameters = _extract_balanced_block(SOURCE, start)
    return {
        match.group(1)
        for match in re.finditer(r'"([A-Za-z0-9_]+)\.\$"\s*=\s*"\$\.([A-Za-z0-9_]+)"', parameters)
        if match.group(1) == match.group(2)
    } - {"execution_arn"}


def test_normalize_config_resolution_error_includes_render_pr_state_keys():
    state = {
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7},
        "settings": {"ssm_openci_tf_github_token": "/openci-tf/github-token"},
        "run_id": "outer-run",
        "notification_target": {"type": "github_pr"},
        "action": "plan",
        "deadline_at": "2999-01-01T00:00:00Z",
    }
    normalized = render_handler.handler(
        {"normalize_config_error": True, "state": state}, object()
    )
    assert _render_pr_state_input_keys() <= set(normalized)


def test_render_consumer_normalizes_config_resolution_error():
    state = {
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7},
        "settings": {"ssm_openci_tf_github_token": "/openci-tf/github-token"},
        "run_id": "outer-run",
        "notification_target": {"type": "github_pr"},
        "action": "plan",
    }
    assert render_handler.handler(
        {"normalize_config_error": True, "state": state}, object()
    ) == {
        **state,
        "deadline_at": None,
        "config_resolution_failed": True,
        "steps": [],
        "step_index": 0,
        "step_count": 0,
        "outcomes": [
            {
                "folder": "config",
                "status": "infrastructure_error",
                "error": "configuration resolution failed",
            }
        ],
        "skipped": [],
        "no_op_reason": None,
        "folders": [],
        "all_flag": False,
        "affected_flag": False,
        "requested_comment_id": None,
        "requested_comment_body": None,
        "intent_comment_id": None,
        "consumed_confirm_token": None,
        "confirm_token": None,
        "pipeline_plan_focus": None,
        "pipeline_mutation_plan_first": None,
        "pending_mutation_action": None,
    }


def test_merged_intent_failure_comment_keeps_routed_action(monkeypatch):
    bodies: list[str] = []
    monkeypatch.setattr(render_handler, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(render_handler, "GitHubClient", lambda _token: object())
    monkeypatch.setattr(
        render_handler, "_delete_and_repost_unmanaged", lambda _client, _repo, _pr, body: bodies.append(body)
    )
    monkeypatch.setattr(
        render_handler, "_delete_transient_status_comment", lambda *_args: None
    )

    render_handler.handler(
        {
            "pipeline_failure": {
                "failed_step": "CreateIntent",
                "action": "destroy",
            },
            "webhook_info": {"repo_name": "org/repo", "pr_number": 7},
            "settings": {"ssm_openci_tf_github_token": "/openci-tf/github-token"},
            "run_id": "outer-run",
            "execution_arn": "arn:aws:states:us-east-1:123456789012:execution:openci-tf:run",
        },
        object(),
    )

    assert len(bodies) == 1
    assert "failed at CreateIntent (destroy)" in bodies[0]


def test_render_pipeline_failure_preserves_state_for_finalize():
    """Live bug: RecordStoppedRun with ResultPath $ replaced the state, so
    FinalizeRun lost map_items/outcomes and never released folder locks."""
    block = _state_block(SOURCE, "RecordStoppedRun")
    assert 'ResultPath = "$.render_flags"' in block


def test_failure_marker_pass_states_preserve_state():
    """Every Fail* Pass state must inject pipeline_failure via ResultPath and
    never rebuild a minimal state (live bug: FinalizeRun lost map_items and
    left folder locks held after mutation failures)."""
    import re

    for match in re.finditer(r'(Fail[A-Za-z]+) = \{\n        [\s\S]*?\n      \}', SOURCE):
        block = match.group(0)
        if 'Type       = "Pass"' in block or 'Type = "Pass"' in block:
            assert 'ResultPath = "$.pipeline_failure"' in block, match.group(1)
            assert '"webhook_info.$"' not in block, match.group(1)
