"""Unit tests for ``EnvVarCallable`` — Jinja ``env_var()``."""

from __future__ import annotations

import pytest

from abt.context import EnvVarCallable, EnvVarError

env_var = EnvVarCallable()


def test_reads_env_value_as_string_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_X", "hello")
    assert env_var("ABT_TEST_X") == "hello"


def test_missing_and_no_default_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_TEST_MISSING", raising=False)
    with pytest.raises(EnvVarError, match="ABT_TEST_MISSING"):
        env_var("ABT_TEST_MISSING")


def test_missing_returns_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_TEST_MISSING", raising=False)
    assert env_var("ABT_TEST_MISSING", "fallback") == "fallback"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("true", True), ("1", True), ("yes", True), ("on", True), ("false", False), ("0", False), ("off", False)],
)
def test_bool_type_coerces_recognized_spellings(monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("ABT_TEST_FLAG", raw)
    assert env_var("ABT_TEST_FLAG", type="bool") is expected


def test_bool_type_rejects_unrecognized_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_FLAG", "maybe")
    with pytest.raises(EnvVarError, match="not a recognized boolean"):
        env_var("ABT_TEST_FLAG", type="bool")


def test_int_type_coerces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_N", "42")
    assert env_var("ABT_TEST_N", type="int") == 42


def test_int_type_rejects_non_numeric(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_N", "nope")
    with pytest.raises(EnvVarError, match="not a valid int"):
        env_var("ABT_TEST_N", type="int")


def test_float_type_coerces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_F", "3.5")
    assert env_var("ABT_TEST_F", type="float") == 3.5


def test_unsupported_type_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_X", "hello")
    with pytest.raises(EnvVarError, match="unsupported type"):
        env_var("ABT_TEST_X", type="list")


def test_string_default_is_coerced_to_match_declared_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_TEST_MISSING", raising=False)
    assert env_var("ABT_TEST_MISSING", "false", type="bool") is False
    assert env_var("ABT_TEST_MISSING", "7", type="int") == 7


def test_native_default_matching_declared_type_passes_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_TEST_MISSING", raising=False)
    assert env_var("ABT_TEST_MISSING", default=True, type="bool") is True
    assert env_var("ABT_TEST_MISSING", default=7, type="int") == 7
    assert env_var("ABT_TEST_MISSING", default=7, type="float") == 7.0


def test_native_default_mismatching_declared_type_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """``bool`` is an ``int`` subclass in Python — both mismatch directions must still raise."""
    monkeypatch.delenv("ABT_TEST_MISSING", raising=False)
    with pytest.raises(EnvVarError, match="doesn't match the declared type"):
        env_var("ABT_TEST_MISSING", default=1, type="bool")
    with pytest.raises(EnvVarError, match="doesn't match the declared type"):
        env_var("ABT_TEST_MISSING", default=True, type="int")
    with pytest.raises(EnvVarError, match="doesn't match the declared type"):
        env_var("ABT_TEST_MISSING", default=1.5, type="int")


def test_native_default_with_implicit_str_type_is_stringified(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return type must not depend on whether the env var happens to be set.

    A native ``default`` must be validated like an env value when ``type=`` is omitted (implicit ``"str"``).
    """
    monkeypatch.delenv("ABT_TEST_MISSING", raising=False)
    assert env_var("ABT_TEST_MISSING", default=True) == "True"
    assert env_var("ABT_TEST_MISSING", default=7) == "7"

    monkeypatch.setenv("ABT_TEST_MISSING", "false")
    assert env_var("ABT_TEST_MISSING", default=True) == "false"
