"""Unit tests for :mod:`abt.runtime.tool_runtime_settings`.

Guarantees the project-wide safety-net behaviour:

- A ``config.tools.defaults.execution_timeout`` in ``abt.yaml`` applies
  to every tool on the agent, not just those with a frontmatter entry.
- ``ABT_TOOL_EXECUTION_TIMEOUT`` is the env fallback when the project
  config didn't set one.
- Per-tool frontmatter beats both.
- Tools with no cap at any layer are **omitted** from the output so the
  wrapper stays a zero-overhead passthrough on the happy path.
- ``config.tools`` is a distinct choke point from ``config.confirmation``
  — nothing on the confirmation path writes into this resolver.
"""

from __future__ import annotations

import pytest

from abt.infra.tool_runtime import ToolRuntimePolicy
from abt.runtime.agent_spec import ToolRuntimeSpec
from abt.runtime.tool_runtime_settings import resolve_tool_runtimes


def test_no_caps_anywhere_returns_empty_map() -> None:
    """No project default, no env, no per-tool spec → empty map.  The
    wrapper then does not wrap any tool and runs zero bookkeeping per
    invocation on the happy path."""
    out = resolve_tool_runtimes(
        agent_tool_names=["a", "b", "c"],
        agent_tool_runtime_specs={},
        project_tools=None,
        tool_execution_timeout=None,
    )
    assert out == {}


def test_project_default_applies_to_every_tool() -> None:
    """``config.tools.defaults.execution_timeout`` is a true safety net —
    every tool on the agent inherits it, not just those with an entry
    in ``tool_runtime_specs``."""
    out = resolve_tool_runtimes(
        agent_tool_names=["a", "b", "c"],
        agent_tool_runtime_specs={},
        project_tools={"defaults": {"execution_timeout": 300}},
        tool_execution_timeout=None,
    )
    assert out == {
        "a": ToolRuntimePolicy(execution_timeout=300),
        "b": ToolRuntimePolicy(execution_timeout=300),
        "c": ToolRuntimePolicy(execution_timeout=300),
    }


def test_env_default_applies_when_project_default_absent() -> None:
    out = resolve_tool_runtimes(
        agent_tool_names=["slow_tool"],
        agent_tool_runtime_specs={},
        project_tools=None,
        tool_execution_timeout=120,
    )
    assert out == {"slow_tool": ToolRuntimePolicy(execution_timeout=120)}


def test_project_default_wins_over_env_default() -> None:
    out = resolve_tool_runtimes(
        agent_tool_names=["t"],
        agent_tool_runtime_specs={},
        project_tools={"defaults": {"execution_timeout": 60}},
        tool_execution_timeout=300,  # env would be 300 but project wins
    )
    assert out == {"t": ToolRuntimePolicy(execution_timeout=60)}


def test_per_tool_spec_beats_project_and_env_defaults() -> None:
    out = resolve_tool_runtimes(
        agent_tool_names=["critical_tool", "other_tool"],
        agent_tool_runtime_specs={"critical_tool": ToolRuntimeSpec(execution_timeout=10)},
        project_tools={"defaults": {"execution_timeout": 300}},
        tool_execution_timeout=600,
    )
    assert out["critical_tool"].execution_timeout == 10
    assert out["other_tool"].execution_timeout == 300  # project default


def test_invalid_project_default_is_ignored_silently() -> None:
    """Non-numeric / non-positive project defaults are dropped (with a
    warning log we don't assert on here); the env value takes over."""
    out = resolve_tool_runtimes(
        agent_tool_names=["t"],
        agent_tool_runtime_specs={},
        project_tools={"defaults": {"execution_timeout": "not-a-number"}},
        tool_execution_timeout=42,
    )
    assert out == {"t": ToolRuntimePolicy(execution_timeout=42)}


def test_non_mapping_tools_defaults_is_ignored() -> None:
    """``config.tools.defaults: "oops"`` is user error; we should not
    crash — just fall through to env."""
    out = resolve_tool_runtimes(
        agent_tool_names=["t"],
        agent_tool_runtime_specs={},
        project_tools={"defaults": "oops"},
        tool_execution_timeout=10,
    )
    assert out == {"t": ToolRuntimePolicy(execution_timeout=10)}


def test_spec_keyed_by_source_prefix_caps_the_bound_bare_tool_name() -> None:
    """``source__tool`` in frontmatter is bound as the bare ``tool``: the cap must be keyed by what the model emits."""
    out = resolve_tool_runtimes(
        agent_tool_names=["slow_tool", "quick_tool"],
        agent_tool_runtime_specs={"srv__slow_tool": ToolRuntimeSpec(execution_timeout=4)},
        project_tools=None,
        tool_execution_timeout=None,
    )
    assert out == {"slow_tool": ToolRuntimePolicy(execution_timeout=4)}


def test_project_default_covers_bound_tools_that_have_no_spec_entry() -> None:
    """A ``srv__*`` wildcard expands to tools the frontmatter never names; the safety net must still reach them."""
    out = resolve_tool_runtimes(
        agent_tool_names=["expanded_a", "expanded_b"],
        agent_tool_runtime_specs={},
        project_tools={"defaults": {"execution_timeout": 300}},
        tool_execution_timeout=None,
    )
    assert set(out) == {"expanded_a", "expanded_b"}


def test_spec_matches_the_bound_name_the_server_reports_with_different_spelling() -> None:
    """``srv__getAlerts`` selects the server's ``get_alerts``; the cap must follow the same matching."""
    out = resolve_tool_runtimes(
        agent_tool_names=["get_alerts"],
        agent_tool_runtime_specs={"srv__getAlerts": ToolRuntimeSpec(execution_timeout=4)},
        project_tools=None,
        tool_execution_timeout=None,
    )
    assert out == {"get_alerts": ToolRuntimePolicy(execution_timeout=4)}


def test_specs_resolving_to_one_bound_tool_warn_that_only_the_last_applies(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        out = resolve_tool_runtimes(
            agent_tool_names=["search"],
            agent_tool_runtime_specs={
                "srv_a__search": ToolRuntimeSpec(execution_timeout=5),
                "srv_b__search": ToolRuntimeSpec(execution_timeout=300),
            },
            project_tools=None,
            tool_execution_timeout=None,
        )
    assert out == {"search": ToolRuntimePolicy(execution_timeout=300)}
    assert "only the last one applies" in caplog.text


def test_spec_matching_no_bound_tool_warns_instead_of_silently_doing_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        out = resolve_tool_runtimes(
            agent_tool_names=["other_tool"],
            agent_tool_runtime_specs={"srv__missing_tool": ToolRuntimeSpec(execution_timeout=4)},
            project_tools=None,
            tool_execution_timeout=None,
        )
    assert out == {}
    assert "srv__missing_tool" in caplog.text
