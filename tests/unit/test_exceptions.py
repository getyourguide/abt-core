"""Unit tests for :mod:`abt.exceptions` hierarchy."""

from __future__ import annotations

import pytest

from abt.exceptions import (
    AbtError,
    CompilationError,
    InternalError,
    ManifestError,
    ProfileError,
    ProjectConfigError,
    RuntimeExecutionError,
)


def test_abt_error_str_and_fields() -> None:
    e = AbtError("oops", code="E_TEST", hint="try again", exit_code=3)
    assert str(e) == "oops"
    assert e.code == "E_TEST"
    assert e.hint == "try again"
    assert e.exit_code == 3


@pytest.mark.parametrize(
    "cls",
    [
        ProjectConfigError,
        ProfileError,
        ManifestError,
        CompilationError,
        RuntimeExecutionError,
        InternalError,
    ],
)
def test_subclasses_default_exit_code_two(cls: type[AbtError]) -> None:
    e = cls("msg")
    assert isinstance(e, AbtError)
    assert e.exit_code == 2


def test_compilation_error_can_override_exit_code() -> None:
    e = CompilationError("compile broke", exit_code=1)
    assert e.exit_code == 1


def test_raise_boundary_error_maps_runtime_failures_to_exit_code_one() -> None:
    from abt.exceptions import raise_boundary_error

    err = raise_boundary_error(ValueError("runtime boom"))
    assert isinstance(err, RuntimeExecutionError)
    assert err.exit_code == 1
    assert err.code == "E_RUNTIME"
