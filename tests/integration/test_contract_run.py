"""Integration: contract validation after a mocked successful stream (no live LLM)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.core.components.stream_processor import StreamProcessor
from abt.profiles.models import ProfileTarget
from abt.project import ProjectConfig, ProjectContext
from abt.runtime import AgentConfig
from abt.runtime_context import reset_runtime, set_runtime


@pytest.mark.integration
def test_mocked_stream_contract_validation_sets_structured(tmp_path: Path) -> None:
    """End-to-end path: stream success + ``apply_output_schema_validation`` (patched processor)."""
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    from pydantic import BaseModel, Field

    class _Answer(BaseModel):
        text: str = Field(min_length=1)

    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    set_runtime(ProfileTarget(type="openai", model_id="gpt-4o-mini"), ProjectConfig.from_abt_yaml(tmp_path))
    try:
        cfg = AgentConfig(
            name="x",
            system_prompt="sys",
            output_schema=_Answer,
        )
        fake_out = MagicMock()
        fake_out.had_text = True
        fake_out.full_text = '{"text": "ok"}'
        fake_out.footnote = ""
        fake_out.recursion_limited = False
        fake_out.tools_used = ()
        fake_out.total_in = 0
        fake_out.total_out = 0
        fake_out.run_warning = ""

        proc = MagicMock(spec=StreamProcessor)
        proc.execute = AsyncMock(return_value=fake_out)

        from abt.core.orchestrator import run_agent

        async def _go():
            with patch("abt.core.orchestrator.create_agent_from_config", return_value=object()):
                return await run_agent(
                    cfg,
                    "hi",
                    run_results_dir=tmp_path / "target" / "run_results",
                    stream_processor=proc,
                )

        result = asyncio.run(_go())
        assert result.ok is True
        assert result.structured == {"text": "ok"}
    finally:
        reset_runtime()


@pytest.mark.integration
def test_run_agent_passes_custom_run_results_dir_to_create_agent(tmp_path: Path) -> None:
    """Orchestrator must forward a non-default ``run_results_dir`` into :func:`create_agent_from_config`."""
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    set_runtime(ProfileTarget(type="openai", model_id="gpt-4o-mini"), ProjectConfig.from_abt_yaml(tmp_path))
    try:
        custom_rr = (tmp_path / "non_default_workspace" / "target" / "run_results").resolve()
        custom_rr.mkdir(parents=True)
        cfg = AgentConfig(name="x", system_prompt="sys")
        fake_out = MagicMock()
        fake_out.had_text = True
        fake_out.full_text = "ok"
        fake_out.footnote = ""
        fake_out.recursion_limited = False
        fake_out.tools_used = ()
        fake_out.total_in = 0
        fake_out.total_out = 0
        fake_out.run_warning = ""

        proc = MagicMock(spec=StreamProcessor)
        proc.execute = AsyncMock(return_value=fake_out)

        captured: dict[str, Path | None] = {"run_results_dir": None}

        def _capture_create_agent(cfg_arg: AgentConfig, *, run_results_dir: Path | None = None, **_kwargs) -> object:
            captured["run_results_dir"] = run_results_dir
            return object()

        from abt.core.orchestrator import run_agent

        async def _go() -> object:
            with patch(
                "abt.core.orchestrator.create_agent_from_config",
                side_effect=_capture_create_agent,
            ):
                return await run_agent(
                    cfg,
                    "hi",
                    run_results_dir=custom_rr,
                    stream_processor=proc,
                )

        result = asyncio.run(_go())
        assert result.ok is True
        # The orchestrator scopes /workspace/ to a per-run subdir (custom_rr/<rid>/),
        # so create_agent_from_config receives that subdir, not custom_rr itself.
        assert captured["run_results_dir"] is not None
        assert str(captured["run_results_dir"]).startswith(str(custom_rr))
    finally:
        reset_runtime()
