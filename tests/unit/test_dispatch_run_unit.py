"""Unit tests for ``abt.commands.dispatch_run`` (``run_manifest_workflow`` and its helpers)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from abt.artifacts import compile_manifest
from abt.commands.dispatch_run import run_manifest_workflow
from abt.exceptions import RuntimeExecutionError

pytestmark = [pytest.mark.usefixtures("mcp_registry_isolated")]

_TYPE_SMOKE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"


def _base_kw(project_root: Path) -> dict:
    return {
        "merged_template_vars": {},
        "providers_dir": project_root / "providers",
        "skip_sources": True,
        "context_file": None,
        "target": None,
        "profiles_dir": None,
        "workspace": None,
        "final_response": False,
        "show_llm_output": True,
        "output_sink": None,
    }


@pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "message"), [("chat", "is an agent, not a workflow"), ("nope_xyz", "Unknown workflow")]
)
async def test_run_manifest_workflow_accepts_only_workflows(name: str, message: str) -> None:
    """Dispatch is workflows-only: an agent name redirects to ``abt run``, anything else is unknown."""
    m = compile_manifest(_TYPE_SMOKE)
    with pytest.raises(RuntimeExecutionError, match=message) as exc_info:
        await run_manifest_workflow(name, manifest=m, project_root=str(_TYPE_SMOKE), **_base_kw(_TYPE_SMOKE))
    assert exc_info.value.code == "E_UNKNOWN_WORKFLOW"


def _agent_resource(name: str):
    from abt.artifacts import AgentResource

    return AgentResource(
        unique_id=f"agent.t.{name}", name=name, description="d", source_path=f"agents/{name}.md", system_prompt="s"
    )


def test_emit_final_output_calls_sink() -> None:
    """_emit_final_output sends the final text through the output sink."""
    from unittest.mock import MagicMock

    from abt.commands.dispatch_run.node_lifecycle import _emit_final_output

    sink = MagicMock()
    _emit_final_output("final text", sink)
    sink.append_markdown.assert_called_once()
    call_arg = sink.append_markdown.call_args[0][0]
    assert "final text" in call_arg


def test_emit_final_output_falls_back_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    """_emit_final_output writes to stdout when no sink is provided."""
    from abt.commands.dispatch_run.node_lifecycle import _emit_final_output

    _emit_final_output("hello", None)
    captured = capsys.readouterr()
    assert "hello" in captured.out


def test_entry_prompt_returns_empty_when_nothing_to_inherit() -> None:
    """A node with nothing to inherit must NOT get a fabricated user turn.

    ``build_messages`` keys off the empty string to promote the node's upstream context to be
    the task itself. Returning filler prose here instead (the historical
    ``"Proceed with your task."``) is what produced a "context-only background" message
    followed by a content-free instruction — one self-contradictory user turn after the
    provider merges them, and a user-facing incident.
    """
    from abt.commands.dispatch_run.workflow_phase import _entry_prompt

    manifest = SimpleNamespace(agents={"solo": _agent_resource("solo")})
    got = _entry_prompt(
        SimpleNamespace(name="p"),
        manifest,  # type: ignore[arg-type]
        ("solo",),
        None,
        var_callable=lambda *a, **k: "",
    )
    assert got == ""


def test_entry_prompt_override_wins_and_a_real_agent_entry_inherits_nothing() -> None:
    """A real ``AgentResource`` as the first node (workflow ``[START, agent]``) must not read
    ``compiled_prompts``, which ``AgentResource`` does not carry."""
    from abt.commands.dispatch_run.workflow_phase import _entry_prompt

    manifest = SimpleNamespace(agents={"solo": _agent_resource("solo")})
    workflow = SimpleNamespace(name="p")
    var_callable = lambda *a, **k: ""  # noqa: E731

    assert (
        _entry_prompt(workflow, manifest, ("solo",), "  explicit override  ", var_callable=var_callable)  # type: ignore[arg-type]
        == "explicit override"
    )
    assert _entry_prompt(workflow, manifest, ("solo",), None, var_callable=var_callable) == ""  # type: ignore[arg-type]
    assert _entry_prompt(workflow, manifest, ("solo",), "   ", var_callable=var_callable) == ""  # type: ignore[arg-type]
