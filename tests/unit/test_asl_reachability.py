# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Semantic ASL reachability for outer Step Functions definitions."""
from __future__ import annotations

import pytest

from tests.helpers.asl_reachability import (
    dangling_transitions,
    invalid_choice_states,
    render_github_pr_delivery_definition,
    render_intent_request_definition,
    render_mutation_outer_definition,
    render_read_outer_definition,
    unreachable_states,
)
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


@pytest.mark.parametrize(
    "definition_loader",
    [
        render_read_outer_definition,
        lambda: render_mutation_outer_definition("openci_tf_apply"),
        lambda: render_mutation_outer_definition("openci_tf_destroy"),
    ],
    ids=["read", "apply", "destroy"],
)
def test_outer_definition_states_are_reachable(definition_loader):
    definition = definition_loader()
    unreachable = unreachable_states(definition)
    assert unreachable == [], f"unreachable states: {unreachable}"
    dangling = dangling_transitions(definition)
    assert dangling == [], f"dangling transitions: {dangling}"
    invalid_choices = invalid_choice_states(definition)
    assert invalid_choices == [], f"Choice states without Choices: {invalid_choices}"


@pytest.mark.parametrize(
    "definition_loader",
    [
        lambda: render_intent_request_definition("apply"),
        lambda: render_intent_request_definition("destroy"),
    ],
    ids=["apply-request", "destroy-request"],
)
def test_intent_request_definition_states_are_reachable(definition_loader):
    definition = definition_loader()
    assert definition["StartAt"] == "AskForApproval"
    states = definition["States"]
    assert "SaveResultAndUnlock" not in states
    assert "RecordStoppedRun" in states
    assert "StartCommentDelivery" in states
    unreachable = unreachable_states(definition)
    assert unreachable == [], f"unreachable states: {unreachable}"
    dangling = dangling_transitions(definition)
    assert dangling == [], f"dangling transitions: {dangling}"


def test_read_outer_skips_intent_create_machine():
    definition = render_read_outer_definition()
    states = definition["States"]
    assert definition["StartAt"] == "ResolveFoldersAndLock"
    assert "ConfirmApproval" not in states
    assert "AskForApproval" not in states
    assert "StartCommentDelivery" in states
    assert "DecideRunOutcome" in states


@pytest.mark.parametrize(
    "definition_loader",
    [
        render_read_outer_definition,
        lambda: render_mutation_outer_definition("openci_tf_apply"),
        lambda: render_mutation_outer_definition("openci_tf_destroy"),
    ],
    ids=["read", "apply", "destroy"],
)
def test_github_delivery_defers_terminal_route_until_after_delivery(definition_loader):
    definition = definition_loader()
    states = definition["States"]
    delivery = states["StartCommentDelivery"]
    assert delivery["Next"] == "DecideRunOutcome"
    route = states["DecideRunOutcome"]
    assert route["Type"] == "Choice"
    assert route["Default"] == "OutcomeUnavailable"
    failure_choice = next(
        c
        for c in route["Choices"]
        if c.get("And")
        and any(
            item.get("Variable") == "$.render_flags.execution_failed"
            and item.get("BooleanEquals") is True
            for item in c["And"]
        )
    )
    assert failure_choice["Next"] == "RunFailed"
    assert states["IsDeliveryPending"]["Choices"][0]["Next"] == "StartCommentDelivery"


def test_github_pr_delivery_machine_only_replays_publication():
    definition = render_github_pr_delivery_definition()
    assert definition["StartAt"] == "DeliverGithubPR"
    deliver = definition["States"]["DeliverGithubPR"]
    assert deliver["Parameters"]["publish_pending_github_pr"] is True
    assert deliver["Retry"] == [
        {
            "ErrorEquals": [
                "Lambda.ServiceException",
                "Lambda.AWSLambdaException",
                "Lambda.SdkClientException",
                "Lambda.TooManyRequestsException",
                "GitHubCallError",
            ],
            "IntervalSeconds": 2,
            "MaxAttempts": 5,
            "BackoffRate": 2.0,
        }
    ]
    assert "Catch" not in deliver


def test_start_github_delivery_retries_transient_start_and_fails_without_done_swallow():
    definition = render_read_outer_definition()
    start = definition["States"]["StartCommentDelivery"]
    assert start["Parameters"]["Name.$"] == "States.Format('pub-{}', $.run_id)"
    assert start["Next"] == "DecideRunOutcome"
    assert [rule["MaxAttempts"] for rule in start["Retry"]] == [0, 5]
    catches = {name: item["Next"] for item in start["Catch"] for name in item["ErrorEquals"]}
    assert "StepFunctions.ExecutionAlreadyExistsException" in start["Retry"][0]["ErrorEquals"]
    assert catches["StepFunctions.ExecutionAlreadyExistsException"] == "DecideRunOutcome"
    assert catches["States.ALL"] == "DeliveryStartFailed"
    failed = definition["States"]["DeliveryStartFailed"]
    assert failed["Type"] == "Fail"


@pytest.mark.parametrize(
    ("definition_loader", "top_level_count", "nested_count", "removed"),
    [
        (
            render_read_outer_definition,
            24,
            3,
            {
                "RunStepFolders",
                "CollectStepOutcomes",
                "AdvanceOrStop",
                "FailRunStepFolders",
                "FailCollectStepOutcomes",
                "RenderEarlyPlaceholder",
                "RouteResolved",
                "RenderNoOp",
                "FailRenderNoOp",
                "RouteAfterFinalize",
                "ConfigResolutionFailed",
                "CreateApplyIntent",
                "CreateDestroyIntent",
                "FailCreateApplyIntent",
                "FailCreateDestroyIntent",
                "PreparePipelineIntent",
                "ParseCommand",
                "FailParseCommand",
                "RouteAction",
                "CreateIntent",
                "WasRequestAccepted",
            },
        ),
        (
            lambda: render_mutation_outer_definition("openci_tf_apply"),
            31,
            7,
            {"RenderEarlyPlaceholder", "ParseCommand", "FailParseCommand"},
        ),
        (
            lambda: render_mutation_outer_definition("openci_tf_destroy"),
            31,
            7,
            {"RenderEarlyPlaceholder", "ParseCommand", "FailParseCommand"},
        ),
    ],
    ids=["read", "apply", "destroy"],
)
def test_rendered_outer_state_counts_and_removed_states(
    definition_loader, top_level_count, nested_count, removed
):
    definition = definition_loader()
    states = definition["States"]
    if definition_loader is render_read_outer_definition:
        assert definition["StartAt"] == "ResolveFoldersAndLock"
    else:
        assert definition["StartAt"] in {"IsThisAnApply", "IsThisADestroy"}
    assert len(states) == top_level_count
    assert (
        sum(
            len(state.get("Iterator", {}).get("States", {}))
            for state in states.values()
        )
        == nested_count
    )
    assert removed.isdisjoint(states)


def test_rendered_read_iterator_delegates_all_child_envelopes_to_one_consumer():
    definition = render_read_outer_definition()
    top_level_states = definition["States"]
    assert top_level_states["KeepConfigError"]["Type"] == "Task"
    assert top_level_states["KeepConfigError"]["Parameters"] == {
        "normalize_config_error": True,
        "state.$": "$",
    }
    assert top_level_states["AnyFoldersToRun"] == {
        "Type": "Choice",
        "Choices": [{"Variable": "$.map_items[0]", "IsPresent": True, "Next": "RunFoldersTogether"}],
        "Default": "SaveResultAndUnlock",
    }
    maps = [name for name, state in top_level_states.items() if state["Type"] == "Map"]
    assert maps == ["RunFoldersTogether"]
    run_folders = top_level_states["RunFoldersTogether"]
    assert run_folders["ItemsPath"] == "$.map_items"
    assert run_folders["ResultPath"] == "$.outcomes"
    assert run_folders["MaxConcurrency"] == 40
    assert run_folders["Next"] == "SaveResultAndUnlock"
    iterator = run_folders["Iterator"]
    states = iterator["States"]
    assert set(states) == {"RunFolder", "KeepFolderResult", "KeepUncheckedFolder"}
    assert states["RunFolder"]["Next"] == "KeepFolderResult"
    assert states["RunFolder"]["Catch"][0]["Next"] == "KeepFolderResult"
    assert states["KeepFolderResult"]["Type"] == "Task"
    assert states["KeepFolderResult"]["Parameters"] == {
        "normalize_folder_outcome": True,
        "state.$": "$",
    }
    assert states["RunFolder"]["Parameters"]["StateMachineArn"].endswith(
        ":stateMachine:mock-read"
    )


def _collect_state_names(states: dict) -> list[str]:
    names: list[str] = []

    def visit(state_map: dict) -> None:
        for name, state in state_map.items():
            names.append(name)
            if state.get("Type") == "Map" and "Iterator" in state:
                visit(state["Iterator"].get("States", {}))
            if state.get("Type") == "Parallel":
                for branch in state.get("Branches", []):
                    visit(branch.get("States", {}))

    visit(states)
    return names


@pytest.mark.parametrize(
    "definition_loader",
    [
        render_read_outer_definition,
        lambda: render_mutation_outer_definition("openci_tf_apply"),
        lambda: render_mutation_outer_definition("openci_tf_destroy"),
        lambda: load_rendered_run_folder_definition("read"),
        lambda: load_rendered_run_folder_definition("apply"),
        lambda: load_rendered_run_folder_definition("destroy"),
        lambda: render_intent_request_definition("apply"),
        lambda: render_intent_request_definition("destroy"),
    ],
    ids=[
        "read",
        "apply",
        "destroy",
        "run_folder_read",
        "run_folder_apply",
        "run_folder_destroy",
        "apply_request",
        "destroy_request",
    ],
)
def test_rendered_state_machine_state_names_are_globally_unique(definition_loader):
    definition = definition_loader()
    names = _collect_state_names(definition["States"])
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == [], f"duplicate state names: {duplicates}"


@pytest.mark.parametrize(
    ("resource", "expected_child"),
    [
        ("openci_tf_apply", "mock-apply"),
        ("openci_tf_destroy", "mock-destroy"),
    ],
)
def test_rendered_mutation_graph_is_sequential_fail_fast_and_lane_locked(
    resource, expected_child
):
    states = render_mutation_outer_definition(resource)["States"]
    verb = "Apply" if resource == "openci_tf_apply" else "Destroy"
    config_error = states["KeepConfigError"]
    assert config_error["Parameters"] == {"normalize_config_error": True, "state.$": "$"}
    assert config_error["Catch"] == [{"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "NoteResolveFailed"}]
    loop = states[f"{verb}FoldersInOrder"]
    assert loop["MaxConcurrency"] == 1
    assert states["NoteFoldersFailed"]["Result"]["failed_step"] == "RunFoldersSequential"
    folder = loop["Iterator"]["States"]
    assert folder["TimeToCancel"]["Next"] == f"{verb}Folder"
    assert folder[f"{verb}Folder"]["Parameters"]["StateMachineArn"].endswith(f":stateMachine:{expected_child}")
    assert folder[f"{verb}Folder"]["Next"] == "KeepFolderResult"
    assert folder["KeepFolderResult"]["Next"] == "DidFolderSucceed"
    # Everything that is not a confirmed success of this folder ends the loop.
    decision = folder["DidFolderSucceed"]
    assert decision["Default"] == "FolderResultNotConfirmed"
    assert [rule["Next"] for rule in decision["Choices"]] == ["FolderFinished", "StopAtThisFolder"]
    assert folder["StopAtThisFolder"]["Type"] == folder["FolderResultNotConfirmed"]["Type"] == "Fail"
    assert folder["FolderFinished"]["OutputPath"] == "$.kept"