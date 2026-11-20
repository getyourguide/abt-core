"""`create_agent_from_config` partitions `config.subagents` by dispatch mode.

`BackgroundSubagent`-marked entries must be routed to `BackgroundSubagentMiddleware`
and withheld from `create_deep_agent(subagents=...)` — otherwise the model gets both
the blocking `task` tool and the background tools for the same subagent.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from deepagents.backends import StateBackend

from abt.runtime.agent_build.background_subagent import BackgroundSubagent
from abt.runtime.agent_build.background_subagent_middleware import BackgroundSubagentMiddleware
from abt.runtime.config import AgentConfig


def _compiled(name: str) -> dict:
    return {"name": name, "description": f"{name} desc", "runnable": MagicMock(name=f"{name}-runnable")}


def _build(cfg: AgentConfig, tmp_path: Path) -> tuple[MagicMock, list]:
    """Return the patched `create_deep_agent` mock and the middleware list it received."""
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    with (
        patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()) as mock_cda,
        patch("abt.runtime.agent_factory.get_model", return_value=MagicMock()),
        patch("abt.runtime.agent_factory._backend", return_value=StateBackend()),
    ):
        from abt.runtime.agent_factory import create_agent_from_config

        create_agent_from_config(cfg, run_results_dir=run_dir)
    return mock_cda, list(mock_cda.call_args.kwargs["middleware"])


def _background_middleware(middleware: list) -> BackgroundSubagentMiddleware | None:
    return next((m for m in middleware if isinstance(m, BackgroundSubagentMiddleware)), None)


def test_async_subagents_are_routed_to_the_middleware_and_withheld_from_create_deep_agent(
    tmp_path: Path,
) -> None:
    sync_sub = _compiled("sync-sub")
    async_sub = BackgroundSubagent(_compiled("async-sub"))
    cfg = AgentConfig(name="sup", system_prompt="p", subagents=[sync_sub, async_sub])

    mock_cda, middleware = _build(cfg, tmp_path)

    bg = _background_middleware(middleware)
    assert bg is not None
    assert set(bg._subagents_by_name) == {"async-sub"}
    # The sync entry (and only it, besides abt's general-purpose spec) reaches deepagents' `task` tool.
    passed = mock_cda.call_args.kwargs["subagents"]
    assert [s["name"] for s in passed] == ["general-purpose", "sync-sub"]


def test_no_background_middleware_when_every_subagent_is_sync(tmp_path: Path) -> None:
    cfg = AgentConfig(name="sup", system_prompt="p", subagents=[_compiled("sync-sub")])

    mock_cda, middleware = _build(cfg, tmp_path)

    assert _background_middleware(middleware) is None
    assert [s["name"] for s in mock_cda.call_args.kwargs["subagents"]] == ["general-purpose", "sync-sub"]


def test_all_async_agent_passes_no_sync_subagents(tmp_path: Path) -> None:
    """An agent whose every subagent is async still takes the supervisor branch."""
    cfg = AgentConfig(
        name="sup",
        system_prompt="p",
        subagents=[BackgroundSubagent(_compiled("async-sub"))],
        general_purpose_enabled=False,
    )

    mock_cda, middleware = _build(cfg, tmp_path)

    assert mock_cda.call_args.kwargs["subagents"] == []
    bg = _background_middleware(middleware)
    assert bg is not None
    assert set(bg._subagents_by_name) == {"async-sub"}


def test_background_middleware_gets_the_stacks_private_state_keys(tmp_path: Path) -> None:
    """Private control-flow flags must not cross the parent↔background-subagent boundary.

    Regression: the middleware filtered only deepagents' `_EXCLUDED_STATE_KEYS`, so a
    background subagent's own `run_timeout_synthesis_requested` got merged into the
    parent's state and ended the parent's run, misattributed as its own timeout.
    """
    cfg = AgentConfig(
        name="sup",
        system_prompt="p",
        subagents=[BackgroundSubagent(_compiled("async-sub"))],
        middleware_declarations=[{"run_timeout": {"graceful_timeout_seconds": 60}}],
    )

    _, middleware = _build(cfg, tmp_path)

    bg = _background_middleware(middleware)
    assert bg is not None
    private = bg._excluded_state_keys
    assert "run_timeout_synthesis_requested" in private
    # deepagents' own exclusions are still applied on top.
    assert "messages" in private
