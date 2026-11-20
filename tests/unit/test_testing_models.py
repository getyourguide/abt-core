"""Tests for abt.testing.models validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from abt.testing.models import TestCase, TestFile, TestSuite


def test_test_case_min_one_check() -> None:
    with pytest.raises(ValidationError, match="add at least one check"):
        TestCase.model_validate({"name": "t", "prompt": "p"})


def test_test_case_accepts_bench_checks() -> None:
    case = TestCase.model_validate(
        {
            "name": "vague_question",
            "prompt": "is the data broken?",
            "says": ["asks which table or dashboard they mean"],
            "not_called": ["create_ticket"],
            "output": {"route": "clarify"},
        }
    )
    assert case.checks.items() == [
        ("says", "asks which table or dashboard they mean"),
        ("output", "route = 'clarify'"),
        ("not_called", "create_ticket"),
    ]


def test_test_case_rejects_unknown_check() -> None:
    with pytest.raises(ValidationError):
        TestCase.model_validate({"name": "t", "prompt": "p", "say": ["typo"]})


def test_test_suite_min_one_test() -> None:
    with pytest.raises(ValidationError):
        TestSuite.model_validate({"agent": "a", "tests": []})


def test_test_case_runs_and_pass_rate_defaults() -> None:
    tc = TestCase.model_validate(
        {
            "name": "n",
            "prompt": "hello",
            "says": ["c"],
        }
    )
    assert tc.runs == 1
    assert tc.pass_rate == 1.0


def test_test_case_rejects_invalid_runs_and_pass_rate() -> None:
    with pytest.raises(ValidationError):
        TestCase.model_validate(
            {
                "name": "n",
                "prompt": "hello",
                "runs": 0,
                "says": ["c"],
            }
        )
    with pytest.raises(ValidationError):
        TestCase.model_validate(
            {
                "name": "n",
                "prompt": "hello",
                "pass_rate": 1.5,
                "says": ["c"],
            }
        )


def test_test_file_multiple_agents() -> None:
    tf = TestFile.model_validate(
        {
            "agents": [
                {
                    "agent": "a1",
                    "tests": [{"name": "t1", "prompt": "p", "says": ["c"]}],
                },
                {
                    "agent": "a2",
                    "tests": [{"name": "t2", "prompt": "p2", "says": ["c2"]}],
                },
            ]
        }
    )
    assert len(tf.agents) == 2
    assert tf.agents[0].agent == "a1"
    assert tf.agents[1].agent == "a2"


def test_test_file_empty_agents_rejected() -> None:
    with pytest.raises(ValidationError):
        TestFile.model_validate({"agents": []})


def test_test_file_extra_forbidden() -> None:
    with pytest.raises(ValidationError):
        TestFile.model_validate(
            {
                "agents": [
                    {
                        "agent": "a",
                        "tests": [{"name": "t", "prompt": "p", "says": ["c"]}],
                    }
                ],
                "extra_key": "nope",
            }
        )


@pytest.mark.parametrize("check", ["says", "contains", "not_contains", "called", "not_called"])
def test_test_case_rejects_blank_check_entries(check: str) -> None:
    with pytest.raises(ValidationError, match="must not be empty"):
        TestCase.model_validate({"name": "t", "prompt": "p", check: ["  "]})


def test_test_names_cannot_contain_spaces() -> None:
    with pytest.raises(ValidationError, match="must not contain spaces"):
        TestCase(name="late refund", prompt="hi", says=["greets"])
