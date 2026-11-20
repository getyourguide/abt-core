"""The shared check engine (``abt.evaluation``) behind ``abt test``, ``abt bench`` and the ``assert`` transformer."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from abt.evaluation.checks import Output, code_checks, grade
from abt.evaluation.models import DEFAULT_GOLDEN_CRITERIA, Checks


def _failed(out: Output, **checks) -> list[tuple[str, str]]:
    return [(r.kind, r.detail) for r in code_checks(out, Checks(**checks)) if not r.passed]


class _Judge:
    def __init__(self, verdict: tuple[bool, str] = (True, "")) -> None:
        self.verdict = verdict
        self.calls: list[dict] = []

    async def check(self, *, case_input: str, text: str, statements: list[str]) -> list[tuple[bool, str]]:
        self.calls.append({"case_input": case_input, "text": text, "statements": statements})
        return [self.verdict] * len(statements)


def test_matches_searches_the_text() -> None:
    out = Output("", "## Summary\nAll good")
    assert _failed(out, matches=["(?m)^## ", "(?i)all GOOD"]) == []
    assert _failed(out, matches=["^Summary"]) == [("matches", "no match")]


def test_matches_rejects_a_bad_regex_at_load_time() -> None:
    with pytest.raises(ValidationError, match="invalid regular expression"):
        Checks(matches=["("])


def test_json_schema_validates_the_structured_output_first() -> None:
    schema = {"type": "object", "required": ["route"]}
    assert _failed(Output("", "not json", structured={"route": "refund"}), json_schema=schema) == []
    [(kind, detail)] = _failed(Output("", "", structured={"other": 1}), json_schema=schema)
    assert kind == "json_schema" and "'route' is a required property" in detail


def test_json_schema_falls_back_to_the_json_in_the_text() -> None:
    schema = {"type": "object", "required": ["id"]}
    assert _failed(Output("", 'Here:\n```json\n{"id": "z"}\n```'), json_schema=schema) == []
    [(_, detail)] = _failed(Output("", "no json here"), json_schema=schema)
    assert detail.startswith("not JSON")


def test_json_schema_rejects_an_invalid_schema_at_load_time() -> None:
    with pytest.raises(ValidationError, match="invalid JSON Schema"):
        Checks(json_schema={"type": "not-a-type"})


def test_python_sees_text_output_and_no_other_builtins() -> None:
    out = Output("", "hello", structured={"n": 2})
    assert _failed(out, python=['"hell" in text and output["n"] == 2', 'bool(re.search("l+", text))']) == []
    assert _failed(out, python=['"bye" in text']) == [("python", "false")]
    [(_, detail)] = _failed(out, python=['open("x")'])
    assert detail.startswith("error:")


def test_python_rejects_a_syntax_error_at_load_time() -> None:
    with pytest.raises(ValidationError, match="invalid python expression"):
        Checks(python=["text ==="])


def test_budgets() -> None:
    out = Output("", "x", tokens=120, seconds=2.5)
    assert _failed(out, max_tokens=120, max_seconds=3) == []
    assert _failed(out, max_tokens=100, max_seconds=2) == [
        ("max_tokens", "used 120"),
        ("max_seconds", "whole run took 2.5s"),
    ]
    with pytest.raises(ValidationError):
        Checks(max_tokens=0)


def test_called_and_not_called_use_the_tools_seen() -> None:
    out = Output("triage", "", tools=frozenset({"lookup"}))
    results = code_checks(out, Checks(called=["lookup", "write"], not_called=["lookup"]))
    assert [(r.label, r.passed) for r in results] == [
        ("triage called lookup", True),
        ("triage called write", False),
        ("triage did not call lookup", False),
    ]


@pytest.mark.parametrize("path", ["/abs/answer.md", "../outside.md", "answer.txt"])
def test_golden_file_must_be_a_md_inside_the_project(path: str) -> None:
    with pytest.raises(ValidationError, match="golden file"):
        Checks(golden={"file": path})


def test_golden_asks_the_judge_with_the_baseline(tmp_path: Path) -> None:
    (tmp_path / "gold.md").write_text("baseline text\n", encoding="utf-8")
    judge = _Judge((False, "less clear"))
    checks = Checks(golden={"file": "gold.md", "criteria": "is as clear"})
    [result] = asyncio.run(
        grade([(Output("", "cand"), checks)], case_input="Prompt:\np", judge=judge, project_root=tmp_path)
    )
    assert (result.kind, result.passed, result.detail, result.label) == (
        "golden",
        False,
        "less clear",
        'matches gold.md: "is as clear"',
    )
    [call] = judge.calls
    assert call["statements"] == ["is as clear"] and call["text"] == "cand"
    assert call["case_input"] == "Prompt:\np\n\nBaseline answer:\nbaseline text"


def test_golden_fails_without_asking_when_the_baseline_is_missing(tmp_path: Path) -> None:
    judge = _Judge()
    [result] = asyncio.run(
        grade(
            [(Output("", "x"), Checks(golden={"file": "gone.md"}))], case_input="", judge=judge, project_root=tmp_path
        )
    )
    assert not result.passed and "not found" in result.detail and judge.calls == []


def test_golden_default_criteria() -> None:
    assert Checks(golden={"file": "a.md"}).golden.statement == DEFAULT_GOLDEN_CRITERIA


def test_says_is_one_judge_call_per_output() -> None:
    judge = _Judge()
    checks = Checks(says=["a", "b"], contains=["x"])
    results = asyncio.run(grade([(Output("n", "x"), checks)], case_input="in", judge=judge, project_root=None))
    assert [r.kind for r in results] == ["contains", "says", "says"]
    assert len(judge.calls) == 1


def test_require_any_names_every_check() -> None:
    with pytest.raises(ValueError, match="says, contains, not_contains, matches"):
        Checks().require_any()
