# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the parent workflows promise by their shape alone, read from the rendered definitions."""
from __future__ import annotations

from typing import Any

import pytest

from tests.helpers.asl_reachability import (
    render_intent_request_definition,
    render_mutation_outer_definition,
    render_read_outer_definition,
)

_PARENTS = {
    "read": render_read_outer_definition,
    "apply": lambda: render_mutation_outer_definition("openci_tf_apply"),
    "destroy": lambda: render_mutation_outer_definition("openci_tf_destroy"),
    "request": render_intent_request_definition,
}


@pytest.fixture(scope="module", params=list(_PARENTS))
def states(request: pytest.FixtureRequest) -> dict[str, Any]:
    return _PARENTS[request.param]()["States"]


def _rules(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What each variable must be for each destination of a Choice."""
    return {
        rule["Next"]: {
            check["Variable"]: next(value for name, value in check.items() if name.endswith("Equals"))
            for check in rule["And"]
            if any(name.endswith("Equals") for name in check)
        }
        for rule in state["Choices"]
    }


def test_only_an_affirmed_outcome_is_green(states: dict[str, Any]) -> None:
    decision = states["DecideRunOutcome"]
    assert _rules(decision) == {
        "Blocked": {"$.render_flags.blocked": True},
        "RunFailed": {"$.render_flags.execution_failed": True},
        "Done": {"$.render_flags.execution_failed": False},
    }
    assert decision["Default"] == "OutcomeUnavailable"
    assert states["OutcomeUnavailable"]["Type"] == "Fail"


def test_the_comment_delivery_never_changes_the_outcome(states: dict[str, Any]) -> None:
    start = states["StartCommentDelivery"]
    assert start["Next"] == "DecideRunOutcome"
    assert start["ResultPath"] is None
    assert all(catch["ResultPath"] is None for catch in start["Catch"])
    # The work comes first in the console text, also when only the delivery went wrong.
    assert states["DeliveryStartFailed"]["CausePath"].startswith("States.Format('{} ")
    assert states["IsDeliveryPending"]["Default"] == "OutcomeUnavailable"


def test_every_stop_is_recorded_and_keeps_its_first_cause(states: dict[str, Any]) -> None:
    notes = {name: state for name, state in states.items() if name.startswith("Note") and name != "NoteRecoveryFailed"}
    assert notes
    for name, note in notes.items():
        written = note.get("Result") or note["Parameters"]
        assert {key.removesuffix(".$") for key in written} == {"failed_step", "first_cause"}, name
        assert note["ResultPath"] == "$.pipeline_failure", name
        assert note["Next"] == ("RecoverSavedResult" if name == "NoteSaveFailed" else "RecordStoppedRun"), name


def test_nothing_after_the_folders_can_start_one_again(states: dict[str, Any]) -> None:
    seen, todo = set(), ["RecordStoppedRun", "RecoverSavedResult", *(["SaveResultAndUnlock"] if "SaveResultAndUnlock" in states else [])]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        state = states[name]
        assert state["Type"] != "Map"
        todo += [target["Next"] for target in [state, *state.get("Choices", []), *state.get("Catch", [])] if "Next" in target]
        todo += [state["Default"]] if "Default" in state else []
    assert not {"ResolveFoldersAndLock", "ConfirmApproval", "AskForApproval"} & seen


def test_an_approval_request_needs_an_affirmed_answer() -> None:
    states = render_intent_request_definition()["States"]
    assert _rules(states["WasRequestAccepted"]) == {
        "RequestRefused": {"$.intent_failed": True}, "Done": {"$.intent_created": True},
    }
    assert states["WasRequestAccepted"]["Default"] == "NoteRequestFailed"


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_confirmed_run_needs_an_affirmed_approval(action: str) -> None:
    states = render_mutation_outer_definition(f"openci_tf_{action}")["States"]
    assert _rules(states["WasApprovalAccepted"]) == {
        "ApprovalRefused": {"$.intent_failed": True}, "ResolveFoldersAndLock": {"$.intent_confirmed": True},
    }
    assert states["WasApprovalAccepted"]["Default"] == "NoteConfirmFailed"


def test_apply_and_destroy_differ_only_in_their_names() -> None:
    apply, destroy = (render_mutation_outer_definition(f"openci_tf_{action}") for action in ("apply", "destroy"))

    def shape(definition: dict[str, Any], verb: str) -> list[str]:
        names = list(definition["States"]) + list(definition["States"][f"{verb}FoldersInOrder"]["Iterator"]["States"])
        return sorted(name.replace("IsThisAnApply", "Start").replace("IsThisADestroy", "Start").replace(verb, "") for name in names)

    assert shape(apply, "Apply") == shape(destroy, "Destroy")
