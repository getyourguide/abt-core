"""The ``benchmarks/*.yaml`` file format (see ``docs/build/benchmarks.md``)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from abt.evaluation.models import Checks, check_name


class StubResponse(BaseModel):
    """One canned tool response: returned when every ``when`` arg equals the call's arg."""

    model_config = ConfigDict(extra="forbid")

    when: dict[str, Any] = Field(default_factory=dict)
    returns: str


def _stub_list_to_map(items: list[Any]) -> dict[str, Any]:
    """`- push` (no response) and `- jira_create_issue: "Created X"` can be mixed in one list."""
    merged: dict[str, Any] = {}
    for item in items:
        if isinstance(item, str):
            merged[item] = None
        elif isinstance(item, dict) and len(item) == 1:
            merged.update(item)
        else:
            raise ValueError(f"stub list items must be a tool name or `name: response`, got {item!r}")
    return merged


def _stub_map(raw: Any) -> dict[str, list[StubResponse]]:
    """The YAML list (``- push``, ``- name: "text"``, ``- name: [{when, returns}]``) → ``{name: [responses]}``.

    The mapping form is what ``manifest.json`` stores; benchmark files must use the list (the loader checks).
    """
    if raw is None:
        return {}
    if isinstance(raw, list):
        raw = _stub_list_to_map(raw)
    if not isinstance(raw, dict):
        raise ValueError("expected a list of tool names or a mapping of tool names to responses")
    out: dict[str, list[StubResponse]] = {}
    for name, value in raw.items():
        if value is None:
            out[str(name)] = []
        elif isinstance(value, str):
            out[str(name)] = [StubResponse(returns=value)]
        elif isinstance(value, list):
            out[str(name)] = [StubResponse.model_validate(v) for v in value]
        else:
            raise ValueError(f"tool {name!r}: expected nothing, a response string, or a list of {{when, returns}}")
    return out


def _checks_map(raw: Any) -> Any:
    """An empty agent (``escalate:``) means "must have run, nothing else"."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("expected agent names, each with its checks")
    return {str(k): {} if v is None else v for k, v in raw.items()}


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    #: What goes in: the same things you'd pass to ``abt dispatch`` (``-p``, ``--mock-sources``, ``--vars``).
    prompt: str = ""
    sources: dict[str, str] = Field(default_factory=dict)
    vars: dict[str, Any] = Field(default_factory=dict)
    #: ``{agent name: checks}``. A listed agent must have run.
    agents: dict[str, Checks] = Field(default_factory=dict)

    @field_validator("agents", mode="before")
    @classmethod
    def _agents(cls, raw: Any) -> Any:
        return _checks_map(raw)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return check_name(value)


class Benchmark(BaseModel):
    """One ``benchmarks/<name>.yaml`` file, as stored in ``manifest.benchmarks``."""

    model_config = ConfigDict(extra="forbid")

    #: The file name; set by the loader, not a YAML key.
    name: str = ""
    workflow: str
    stub_tools: dict[str, list[StubResponse]] = Field(default_factory=dict)
    cases: list[Case] = Field(default_factory=list)

    @field_validator("stub_tools", mode="before")
    @classmethod
    def _stub_tools(cls, raw: Any) -> Any:
        stubs = _stub_map(raw)
        from abt.contracts.bench import UNSTUBBABLE_TOOLS

        builtin = sorted(set(stubs) & UNSTUBBABLE_TOOLS)
        if builtin:
            raise ValueError(
                f"can't stub {', '.join(builtin)}: built-in agent tools are added after stubbing. "
                "Stub the package/MCP tool that does the write instead."
            )
        return stubs

    def stub_responses(self) -> dict[str, tuple[tuple[dict[str, Any], str], ...]]:
        """``{tool: ((when_args, returns), ...)}`` for the runtime stubs."""
        return {name: tuple((r.when, r.returns) for r in responses) for name, responses in self.stub_tools.items()}


__all__ = ["Benchmark", "Case", "StubResponse"]
