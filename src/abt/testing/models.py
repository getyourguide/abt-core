"""Pydantic models for ``abt test`` suite definitions."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from abt.evaluation.models import Checks, check_name


class TestCase(Checks):
    """One named scenario: a prompt plus the same checks as a benchmark case (``says``, ``called``, …)."""

    __test__ = False  # not a pytest class

    model_config = ConfigDict(extra="forbid")

    name: str
    prompt: str
    context: str | None = None
    runs: int = 1
    pass_rate: float = 1.0

    @model_validator(mode="after")
    def _has_checks(self) -> Self:
        self.require_any()
        return self

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return check_name(value)

    @field_validator("prompt")
    @classmethod
    def _non_empty_str(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("runs")
    @classmethod
    def _runs_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("runs must be >= 1")
        return value

    @field_validator("pass_rate")
    @classmethod
    def _pass_rate_unit_interval(cls, value: float) -> float:
        if value <= 0.0 or value > 1.0:
            raise ValueError("pass_rate must be in (0.0, 1.0]")
        return value


class TestSuite(BaseModel):
    """All tests for a single agent."""

    __test__ = False  # not a pytest class

    model_config = ConfigDict(extra="forbid")

    agent: str
    tests: list[TestCase] = Field(min_length=1)

    @field_validator("agent")
    @classmethod
    def _non_empty_agent(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("agent must be non-empty")
        return stripped


class TestFile(BaseModel):
    """Top-level structure of a test YAML file (dbt-style ``agents:`` list).

    One file can define test suites for multiple agents, making the
    filename irrelevant for logical grouping.
    """

    __test__ = False  # not a pytest class

    model_config = ConfigDict(extra="forbid")

    agents: list[TestSuite] = Field(min_length=1)


class AssertionResult(BaseModel):
    """Outcome of one check."""

    model_config = ConfigDict(extra="forbid")

    type: str
    passed: bool
    reason: str = ""
    #: What was checked, in the benchmark report's words (e.g. ``says "asks for the table"``).
    label: str = ""
    #: Set on judged results (``says``, ``golden``), for the report's ``judge …`` line.
    judge_model_id: str = ""


TestResultDisplayKind = Literal["suite", "comparison_arm", "conversation_turn"]


class TestCaseResult(BaseModel):
    """Outcome of one test case (one agent run + assertions)."""

    __test__ = False  # not a pytest class

    model_config = ConfigDict(extra="forbid")

    agent: str
    test_name: str
    passed: bool
    assertions: list[AssertionResult]
    run_error: str = ""
    #: How :func:`~abt.testing.reporter.print_report` should group and label this row.
    display_kind: TestResultDisplayKind = "suite"
    #: Singular scenario name (comparison or conversation ``name:``) when ``display_kind`` is not ``suite``.
    scenario_title: str = ""
    #: Sub-heading for this row (e.g. ``Arm · model-leaf`` or ``Turn 1``).
    row_caption: str = ""
