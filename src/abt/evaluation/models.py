"""The checks vocabulary (``says``, ``contains``, ``called``, …) shared by ``abt test`` and ``abt bench``.

Pydantic only: the manifest imports this, so it must not pull in LangChain.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

import jsonschema
import orjson
from pydantic import BaseModel, ConfigDict, Field, field_validator

#: What ``golden`` asks the judge when no ``criteria`` is given.
DEFAULT_GOLDEN_CRITERIA = "is at least as accurate, complete and clear as the baseline answer"


def check_name(value: str) -> str:
    """A test or case name, as passed to ``-n``: no spaces, so it never needs shell quoting."""
    name = value.strip()
    if not name:
        raise ValueError("name must not be empty")
    if any(ch.isspace() for ch in name):
        raise ValueError(f"name must not contain spaces, e.g. {'_'.join(name.split())!r}")
    return name


class Golden(BaseModel):
    """Judge the answer against a committed baseline answer (a ``.md`` file under the project root)."""

    model_config = ConfigDict(extra="forbid")

    file: str
    criteria: str = ""

    @field_validator("file")
    @classmethod
    def _file(cls, value: str) -> str:
        path = value.strip()
        if not path.endswith(".md"):
            raise ValueError(f"golden file must end with .md, got {path!r}")
        pure = PurePosixPath(path)
        if pure.is_absolute() or ".." in pure.parts:
            raise ValueError(f"golden file must be a path inside the project, got {path!r}")
        return path

    @property
    def statement(self) -> str:
        return self.criteria.strip() or DEFAULT_GOLDEN_CRITERIA


class Checks(BaseModel):
    """What to check on one agent's output."""

    model_config = ConfigDict(extra="forbid")

    says: list[str] = Field(default_factory=list)
    contains: list[str] = Field(default_factory=list)
    not_contains: list[str] = Field(default_factory=list)
    #: Regular expressions searched in the text (``(?i)`` for case-insensitive).
    matches: list[str] = Field(default_factory=list)
    #: Values in the structured output (``output_schema``), like ``{{ output.route }}`` in workflow edges.
    output: dict[str, Any] = Field(default_factory=dict)
    #: JSON Schema the structured output (else the JSON in the text) must validate against.
    json_schema: dict[str, Any] | bool | None = None
    #: Python expressions that must be truthy; ``text``, ``output``, ``re`` and ``json`` are in scope.
    python: list[str] = Field(default_factory=list)
    called: list[str] = Field(default_factory=list)
    not_called: list[str] = Field(default_factory=list)
    golden: Golden | None = None
    #: Tokens the agent used (in ``abt test``: including the upstream agents it ran).
    max_tokens: int | None = Field(default=None, ge=1)
    #: Wall time of the run, in seconds.
    max_seconds: float | None = Field(default=None, gt=0)

    @field_validator("says", "contains", "not_contains", "matches", "python", "called", "not_called")
    @classmethod
    def _no_blank(cls, values: list[str]) -> list[str]:
        # A blank ``contains`` always matches and a blank ``says`` asks the judge nothing.
        if any(not str(v).strip() for v in values):
            raise ValueError("entries must not be empty")
        return values

    @field_validator("matches")
    @classmethod
    def _regexes(cls, values: list[str]) -> list[str]:
        for pattern in values:
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from exc
        return values

    @field_validator("json_schema")
    @classmethod
    def _schema(cls, value: dict[str, Any] | bool | None) -> dict[str, Any] | bool | None:
        if value is not None:
            try:
                jsonschema.Draft202012Validator.check_schema(value)
            except jsonschema.SchemaError as exc:
                raise ValueError(f"invalid JSON Schema: {exc.message}") from exc
        return value

    @field_validator("python")
    @classmethod
    def _expressions(cls, values: list[str]) -> list[str]:
        for expr in values:
            try:
                compile(expr, "<check:python>", "eval")
            except SyntaxError as exc:
                raise ValueError(f"invalid python expression {expr!r}: {exc.msg}") from exc
        return values

    @property
    def checks(self) -> Checks:
        """Just the checks, when this is a model that adds fields (a test case, a conversation turn)."""
        return Checks.model_validate(self.model_dump(include=set(Checks.model_fields)))

    def require_any(self) -> None:
        """A test, case or turn without a single check passes vacuously; refuse it."""
        if self.checks == Checks():
            raise ValueError(f"add at least one check: {', '.join(Checks.model_fields)}")

    def items(self) -> list[tuple[str, str]]:
        """``[(check, what)]``, e.g. ``("says", "asks for the table")``, ``("output", "route = 'refund'")``."""
        out = [(kind, str(v)) for kind in ("says", "contains", "not_contains", "matches") for v in getattr(self, kind)]
        out += [("output", f"{k} = {v!r}") for k, v in self.output.items()]
        if self.json_schema is not None:
            out.append(("json_schema", orjson.dumps(self.json_schema, option=orjson.OPT_SORT_KEYS).decode()))
        out += [("python", v) for v in self.python]
        out += [(kind, str(v)) for kind in ("called", "not_called") for v in getattr(self, kind)]
        if self.golden is not None:
            out.append(("golden", f"{self.golden.statement} ({self.golden.file})"))
        if self.max_tokens is not None:
            out.append(("max_tokens", str(self.max_tokens)))
        if self.max_seconds is not None:
            out.append(("max_seconds", f"{self.max_seconds:g}"))
        return out


__all__ = ["DEFAULT_GOLDEN_CRITERIA", "Checks", "Golden", "check_name"]
