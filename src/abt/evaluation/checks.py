"""Grade an agent's output against :class:`~abt.evaluation.models.Checks`: the one check engine.

``abt test``, ``abt bench`` and the ``assert`` transformer all go through here. The free checks run in
:func:`code_checks`; :func:`grade` adds the judged ones (``says``, ``golden``).
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import jsonschema

from abt.runtime.output_schema import parse_model_output_json

if TYPE_CHECKING:
    from abt.contracts.types import RunResult
    from abt.evaluation.judge import Judge
    from abt.evaluation.models import Checks, Golden


@dataclass(frozen=True)
class CheckResult:
    #: Human-readable check, quoting what the user wrote, e.g. ``slack_reply says "asks for the table"``.
    label: str
    passed: bool
    detail: str = ""
    #: Which check produced this: ``says``, ``contains``, ``output``, ``called``, … (``ran`` for a missing node).
    kind: str = ""


@dataclass(frozen=True)
class Output:
    """What one agent produced, as the checks see it."""

    #: Prefix for labels (the agent name); empty for a bare label.
    where: str
    text: str
    structured: Any = None
    tools: frozenset[str] = frozenset()
    tokens: int = 0
    seconds: float = 0.0


def tools_called(rr: RunResult) -> frozenset[str]:
    """Tools/subagents this node itself called (not the upstream chain rolled into ``tools_used``)."""
    if rr.dep_results:
        return frozenset((*rr.own_tools_used, *rr.own_agents_used))
    return frozenset((*rr.tools_used, *rr.agents_used))


_MISSING = object()

#: Names a ``python`` check sees besides ``text`` and ``output``; no other builtins.
_PYTHON_SCOPE: dict[str, Any] = {
    "re": re,
    "json": json,
    "bool": bool,
    "int": int,
    "float": float,
    "str": str,
    "len": len,
    "any": any,
    "all": all,
}


def _field_value(structured: Any, key: str) -> Any:
    if isinstance(structured, dict):
        return structured.get(key, _MISSING)
    return getattr(structured, key, _MISSING)


def _json_instance(out: Output) -> Any:
    """The structured output as plain JSON data, else the JSON in the text (raises ``JSONDecodeError``)."""
    if out.structured is not None:
        dump = getattr(out.structured, "model_dump", None)
        return dump(mode="json") if callable(dump) else out.structured
    return parse_model_output_json(out.text)


def _schema_error(out: Output, schema: Any) -> str:
    try:
        instance = _json_instance(out)
    except json.JSONDecodeError as exc:
        return f"not JSON: {exc.msg}"
    error = jsonschema.exceptions.best_match(jsonschema.Draft202012Validator(schema).iter_errors(instance))
    return "" if error is None else error.message


def _python_error(out: Output, expr: str) -> str:
    """Restricted eval; not a security boundary, test files are trusted project code."""
    scope = {**_PYTHON_SCOPE, "text": out.text, "output": out.structured}
    try:
        ok = bool(eval(compile(expr, "<check:python>", "eval"), {"__builtins__": {}}, scope))
    except Exception as exc:
        return f"error: {exc}"
    return "" if ok else "false"


def _label(out: Output, what: str) -> str:
    return f"{out.where} {what}" if out.where else what


def _text_checks(checks: Checks, text: str) -> list[tuple[str, str, str]]:
    rows = [("contains", f'contains "{s}"', "" if s in text else "not found") for s in checks.contains]
    rows += [("not_contains", f'does not contain "{s}"', "found" if s in text else "") for s in checks.not_contains]
    rows += [("matches", f"matches /{p}/", "" if re.search(p, text) else "no match") for p in checks.matches]
    return rows


def _output_checks(checks: Checks, out: Output) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for key, want in checks.output.items():
        got = _MISSING if out.structured is None else _field_value(out.structured, key)
        if out.structured is None:
            detail = "no structured output"
        else:
            detail = "field missing" if got is _MISSING else ("" if got == want else f"got {got!r}")
        rows.append(("output", f"{key} = {want!r}", detail))
    if checks.json_schema is not None:
        rows.append(("json_schema", "matches the JSON schema", _schema_error(out, checks.json_schema)))
    rows += [("python", f"python `{expr}`", _python_error(out, expr)) for expr in checks.python]
    return rows


def _run_checks(checks: Checks, out: Output) -> list[tuple[str, str, str]]:
    rows = [("called", f"called {n}", "" if n in out.tools else "not called") for n in checks.called]
    rows += [("not_called", f"did not call {n}", "was called" if n in out.tools else "") for n in checks.not_called]
    if checks.max_tokens is not None:
        over = out.tokens > checks.max_tokens
        rows.append(("max_tokens", f"used at most {checks.max_tokens} tokens", f"used {out.tokens}" if over else ""))
    if checks.max_seconds is not None:
        over = out.seconds > checks.max_seconds
        rows.append(
            # Wall time of the whole run, not this agent's share — say so in the label.
            (
                "max_seconds",
                f"whole run took at most {checks.max_seconds:g}s",
                f"whole run took {out.seconds:.1f}s" if over else "",
            )
        )
    return rows


def code_checks(out: Output, checks: Checks) -> list[CheckResult]:
    """Every check that needs no model call, in the order of :meth:`Checks.items`. An empty detail passes."""
    rows = _text_checks(checks, out.text) + _output_checks(checks, out) + _run_checks(checks, out)
    return [CheckResult(_label(out, what), not detail, detail, kind) for kind, what, detail in rows]


def _baseline(golden: Golden, project_root: Path | None) -> tuple[str, str]:
    """``(baseline text, "")``, or ``("", why it can't be read)``."""
    anchor = (project_root or Path.cwd()).resolve()
    path = (anchor / golden.file).resolve()
    if not path.is_relative_to(anchor):
        return "", f"baseline is outside the project: {golden.file}"
    if not path.is_file():
        return "", f"baseline not found: {golden.file}"
    return path.read_text(encoding="utf-8").strip(), ""


async def _golden(
    out: Output, golden: Golden, *, case_input: str, judge: Judge, project_root: Path | None
) -> CheckResult:
    label = _label(out, f'matches {golden.file}: "{golden.statement}"')
    baseline, error = await asyncio.to_thread(_baseline, golden, project_root)
    if error:
        return CheckResult(label, False, error, "golden")
    [(ok, reason)] = await judge.check(
        case_input=f"{case_input}\n\nBaseline answer:\n{baseline}", text=out.text, statements=[golden.statement]
    )
    return CheckResult(label, ok, reason, "golden")


async def _says(out: Output, says: list[str], *, case_input: str, judge: Judge) -> list[CheckResult]:
    outcome = await judge.check(case_input=case_input, text=out.text, statements=says)
    return [
        CheckResult(_label(out, f'says "{statement}"'), ok, reason, "says")
        for statement, (ok, reason) in zip(says, outcome, strict=True)
    ]


async def grade(
    outputs: list[tuple[Output, Checks]], *, case_input: str, judge: Judge, project_root: Path | None
) -> list[CheckResult]:
    """All checks for each output; one judge call per output's ``says``, one per ``golden``."""
    results: list[CheckResult] = []
    judged: list[Any] = []
    for out, checks in outputs:
        results += code_checks(out, checks)
        if checks.says:
            judged.append(_says(out, checks.says, case_input=case_input, judge=judge))
        if checks.golden is not None:
            judged.append(_golden(out, checks.golden, case_input=case_input, judge=judge, project_root=project_root))
    for verdict in await asyncio.gather(*judged):
        results += verdict if isinstance(verdict, list) else [verdict]
    return results


__all__ = ["CheckResult", "Output", "code_checks", "grade", "tools_called"]
