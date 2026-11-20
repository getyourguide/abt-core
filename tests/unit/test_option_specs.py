"""Static parity for the runner option-spec table (replaces runtime parity machinery).

Three surfaces must agree: OPTION_SPECS, RunnerInvokeOptions fields, and the
Click commands that forward flags to the runner. Drift fails here at test
time instead of via doctor rules at runtime.
"""

from __future__ import annotations

from dataclasses import fields

from abt.runner.cli_args import RunnerInvokeOptions
from abt.runner.option_spec import INVOKE_KWARG_NAMES, OPTION_SPECS


def test_specs_match_runner_invoke_options_fields() -> None:
    spec_names = {spec.name for spec in OPTION_SPECS}
    field_names = {f.name for f in fields(RunnerInvokeOptions)} - {"command"}
    assert spec_names == field_names, (
        f"missing specs: {sorted(field_names - spec_names)}; specs without fields: {sorted(spec_names - field_names)}"
    )


def test_spec_names_flags_and_kwargs_are_unique() -> None:
    names = [spec.name for spec in OPTION_SPECS]
    assert len(names) == len(set(names))

    all_flags = [f for spec in OPTION_SPECS for f in (*spec.flags, *spec.neg_flags)]
    assert len(all_flags) == len(set(all_flags)), "CLI flag claimed by two specs"

    kwarg_names = [name for spec in OPTION_SPECS for name in ((spec.kwarg or spec.name), *spec.aliases)]
    assert len(kwarg_names) == len(set(kwarg_names)), "invoke kwarg claimed by two specs"
    assert frozenset(kwarg_names) == INVOKE_KWARG_NAMES


def test_spec_defaults_match_dataclass_defaults() -> None:
    dataclass_defaults = {f.name: f.default for f in fields(RunnerInvokeOptions)}
    for spec in OPTION_SPECS:
        if spec.name == "project_root":
            continue  # spec default is None so the runner's default_project_root can apply
        assert dataclass_defaults[spec.name] == spec.default, (
            f"{spec.name}: spec default {spec.default!r} != field default {dataclass_defaults[spec.name]!r}"
        )


def test_click_dispatch_exposes_dispatch_only_flags() -> None:
    from abt.cli.dispatch import _dispatch_cmd

    dispatch_only = {spec.name for spec in OPTION_SPECS if spec.flags and spec.commands == frozenset({"dispatch"})}
    click_params = {p.name for p in _dispatch_cmd.params}
    missing = dispatch_only - click_params
    assert not missing, f"Click dispatch missing runner dispatch flags: {sorted(missing)}"


def test_generated_usage_messages_name_the_flag() -> None:
    for spec in OPTION_SPECS:
        if spec.commands is None:
            continue
        msg = spec.usage_message()
        assert "is only supported for" in msg
        if spec.only_msg is None:
            assert spec.label in msg
