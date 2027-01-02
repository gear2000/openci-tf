# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SHA-256 of the generated folder script. A new digest means the script changed."""

from __future__ import annotations

import hashlib

import pytest

from src.domain.cmd_builder.script_generator import ScriptParams, render

CHECKED = {
    "check_digests": (("0.rego", "a" * 64), ("checks.py", "b" * 64)),
    "rules_pin": ("c" * 40, "d" * 40),
    "rule_paths": (".openci_tf/rules/tags.rego",),
}


def _script(verb: str, *, focused: bool, checked: bool) -> str:
    return render(
        ScriptParams(
            verb=verb,
            execution_target="codebuild" if verb in {"apply", "destroy"} else "lambda",
            binary="tofu",
            binary_version="1.10.6",
            folder="infra/vpc",
            normalize_drift=verb == "drift",
            extra_flags=("-var-file=prod.tfvars",),
            pipeline_plan_focus=focused,
            execution_budget=900,
            **(CHECKED if checked else {}),
        )
    )


@pytest.mark.parametrize(
    ("verb", "focused", "checked", "digest"),
    [
        ("plan", False, False, "c4be326823ff70df56b913242cd25a359f2a87bc207f143ddf9f4f42b664c043"),
        ("plan", False, True, "4bc085011b6b4ff81c51bd818f46279ebf5d9e7f0d11c1456a5d718aad89ed78"),
        ("plan", True, False, "d31261f8f011facf718d612f08ce74ea9aad45a51265911ecfe7f667163c340c"),
        ("plan", True, True, "c99b9a7ce42b3ee4278137f21d734b185651be4d0288829219589c0051097709"),
        ("report", False, False, "c4be326823ff70df56b913242cd25a359f2a87bc207f143ddf9f4f42b664c043"),
        ("report", False, True, "4bc085011b6b4ff81c51bd818f46279ebf5d9e7f0d11c1456a5d718aad89ed78"),
        ("report", True, False, "d31261f8f011facf718d612f08ce74ea9aad45a51265911ecfe7f667163c340c"),
        ("report", True, True, "c99b9a7ce42b3ee4278137f21d734b185651be4d0288829219589c0051097709"),
        ("plan_destroy", False, False, "866a022cec4a09b2568bea96ba76d185644153653ec03e443d96118236dddf8b"),
        ("plan_destroy", False, True, "566c1d11e0b3ab6e39ce6bf9b8e9e7b8c1fe85cc281433e0b3ebdb1bde5db14a"),
        ("plan_destroy", True, False, "866a022cec4a09b2568bea96ba76d185644153653ec03e443d96118236dddf8b"),
        ("plan_destroy", True, True, "566c1d11e0b3ab6e39ce6bf9b8e9e7b8c1fe85cc281433e0b3ebdb1bde5db14a"),
        ("drift", False, False, "8e7d5ad8756bc4b978f1430662d49b955e0ad19f17377632783a09632b5de599"),
        ("drift", True, False, "8e7d5ad8756bc4b978f1430662d49b955e0ad19f17377632783a09632b5de599"),
        ("apply", False, False, "19e55271f7f18b586500cf3f8346d69330997433335636ba6bae16145d17a198"),
        ("apply", True, False, "19e55271f7f18b586500cf3f8346d69330997433335636ba6bae16145d17a198"),
        ("destroy", False, False, "75cad4acc6d26c3dd7fa8b105faebf44436aa17971a0a375c5f30f6b783285e7"),
        ("destroy", True, False, "75cad4acc6d26c3dd7fa8b105faebf44436aa17971a0a375c5f30f6b783285e7"),
    ],
)
def test_script_sha256_per_action(verb, focused, checked, digest):
    script = _script(verb, focused=focused, checked=checked)

    assert hashlib.sha256(script.encode()).hexdigest() == digest


@pytest.mark.parametrize("verb", ["drift", "apply", "destroy"])
@pytest.mark.parametrize("focused", [False, True])
def test_checked_script_without_a_saved_plan_is_refused(verb, focused):
    with pytest.raises(ValueError) as caught:
        _script(verb, focused=focused, checked=True)

    assert str(caught.value) == "checks require a saved plan"
