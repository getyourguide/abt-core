from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.runtime import AgentConfig, create_agent_from_config
from abt.runtime.agent_factory import _vanilla_skill_roots
from abt.skills import AbtSkillsMiddleware


def test_vanilla_skill_roots_keeps_only_existing_directories(tmp_path: Path) -> None:
    keep_dir = tmp_path / "keep"
    keep_dir.mkdir()
    file_path = tmp_path / "file.txt"
    file_path.write_text("x")

    cfg = AgentConfig(
        name="a",
        system_prompt="prompt",
        skills=["skills/keep", "skills/file", "skills/missing"],
    )

    with patch("abt.runtime.agent_factory.get_package_root", return_value=tmp_path):
        with patch(
            "abt.runtime.agent_factory.virtual_skill_path_to_disk",
            side_effect=[keep_dir, file_path, None],
        ):
            roots = _vanilla_skill_roots(cfg, run_results_dir=tmp_path / "rr")

    assert roots == ([keep_dir], {})


def test_create_agent_from_config_agent_uses_langchain_and_skills_middleware(tmp_path: Path) -> None:
    cfg = AgentConfig(
        name="vanilla",
        system_prompt="prompt",
        tools=["t1"],
        skills=["/.agents/skills/demo"],
    )

    with patch("abt.runtime.agent_factory.get_model", return_value="MODEL"):
        with patch("abt.runtime.agent_factory._vanilla_skill_roots", return_value=([tmp_path], {})):
            with patch("abt.runtime.agent_factory.lc_create_agent", return_value=MagicMock()) as mock_lc:
                with patch("abt.runtime.agent_factory.create_deep_agent") as mock_deep:
                    result = create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=MagicMock())

    assert result is mock_lc.return_value
    kwargs = mock_lc.call_args.kwargs
    assert kwargs["model"] == "MODEL"
    assert kwargs["tools"] == ["t1"]
    assert kwargs["system_prompt"] == "prompt"
    assert any(isinstance(m, AbtSkillsMiddleware) for m in kwargs["middleware"])
    mock_deep.assert_not_called()


def test_create_agent_from_config_agent_skips_skills_middleware_when_no_roots(tmp_path: Path) -> None:
    cfg = AgentConfig(
        name="vanilla",
        system_prompt="prompt",
        skills=["/.agents/skills/demo"],
    )

    with patch("abt.runtime.agent_factory.get_model", return_value="MODEL"):
        with patch("abt.runtime.agent_factory._vanilla_skill_roots", return_value=([], {})):
            with patch("abt.runtime.agent_factory.lc_create_agent", return_value=MagicMock()) as mock_lc:
                create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=MagicMock())

    middleware = mock_lc.call_args.kwargs["middleware"]
    assert not any(isinstance(m, AbtSkillsMiddleware) for m in middleware)


def test_create_agent_from_config_deep_agent_uses_deep_runtime_defaults(tmp_path: Path) -> None:
    cfg = AgentConfig(
        name="deep",
        system_prompt="prompt",
        tools=["t1"],
        subagents=[{"name": "child"}],
        skills=[],
        skill_allowlist={"/.agents/skills": frozenset({"a"})},
    )

    with patch("abt.runtime.agent_backend.snapshot_context_for_run", return_value=None):
        with patch("abt.runtime.agent_factory.get_model", return_value="MODEL"):
            with patch("abt.runtime.agent_factory._backend", return_value="INNER") as mock_backend:
                with patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()) as mock_deep:
                    with patch("abt.runtime.agent_factory.lc_create_agent") as mock_lc:
                        result = create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=MagicMock())

    assert result is mock_deep.return_value
    mock_backend.assert_called_once_with(
        None,
        run_results_dir=tmp_path,
        extra_routes=[],
        context_root=None,
        skill_allowmap={"/.agents/skills": frozenset({"a"})},
    )
    kwargs = mock_deep.call_args.kwargs
    # The built backend goes to deepagents as-is: a wrapper would hide its type.
    assert kwargs["backend"] == "INNER"
    assert kwargs["name"] == "deep-supervisor"
    assert kwargs["model"] == "MODEL"
    assert kwargs["tools"] == ["t1"]
    gp, *declared = kwargs["subagents"]
    assert gp["name"] == "general-purpose", "abt supplies the general-purpose spec so it runs abt's tool stack"
    assert "skills" not in gp
    assert declared == [{"name": "child"}]
    # Skills are opt-in: no ``skills:`` means no SkillsMiddleware, not a ``/.agents/skills/`` default.
    assert kwargs["skills"] is None
    mock_lc.assert_not_called()


def test_create_agent_from_config_rejects_non_int_recursion_limit(tmp_path: Path) -> None:
    class _WithConfig:
        def with_config(self, _cfg: object) -> object:
            return self

    cfg = AgentConfig(
        name="vanilla",
        system_prompt="prompt",
        recursion_limit="not-an-int",  # type: ignore[arg-type]
    )

    with patch("abt.runtime.agent_factory.get_model", return_value="MODEL"):
        with patch("abt.runtime.agent_factory.lc_create_agent", return_value=_WithConfig()):
            with pytest.raises(TypeError, match="Invalid recursion_limit"):
                create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=MagicMock())
