"""Integration: output_schema dotted paths resolve against contracts/ at config build time."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.exceptions import CompilationError
from abt.project import ProjectConfig, ProjectContext
from abt.runtime.config_scanner import scan_agent_configs_from_manifest
from abt.runtime_context import reset_runtime, set_runtime


def _write_minimal_contract_project(root: Path) -> None:
    (root / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    (root / "few_shots").mkdir(exist_ok=True)
    (root / "prompts").mkdir(exist_ok=True)
    agents = root / "agents"
    agents.mkdir()
    (agents / "contract_agent.md").write_text(
        """---
description: Agent with output contract.
output_schema: demo.Answer
---

You are a test agent.
""",
        encoding="utf-8",
    )
    contracts = root / "contracts"
    contracts.mkdir()
    (contracts / "demo.py").write_text(
        """
from pydantic import BaseModel

class Answer(BaseModel):
    text: str
""",
        encoding="utf-8",
    )


@pytest.mark.integration
def test_manifest_preserves_output_schema_string(tmp_path: Path) -> None:
    _write_minimal_contract_project(tmp_path)
    manifest = compile_manifest(tmp_path)
    assert "contract_agent" in manifest.agents
    assert manifest.agents["contract_agent"].output_schema == "demo.Answer"


@pytest.mark.integration
def test_build_resolves_contract_to_pydantic_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_minimal_contract_project(tmp_path)
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    manifest = compile_manifest(tmp_path)
    from pydantic import BaseModel

    from abt.profiles.models import ProfileTarget
    from abt.runtime import base as runtime_base

    monkeypatch.setattr(runtime_base, "discover_tools", lambda: {})
    set_runtime(
        ProfileTarget(type="openai", model_id="gpt-4o-mini"),
        ProjectConfig.from_abt_yaml(tmp_path),
    )
    try:
        factories = scan_agent_configs_from_manifest(manifest, project_root=tmp_path)
        rr = tmp_path / "target" / "run_results"
        rr.mkdir(parents=True, exist_ok=True)
        cfg = asyncio.run(factories["contract_agent"](rr))
        assert cfg.output_schema is not None
        assert issubclass(cfg.output_schema, BaseModel)
        assert cfg.output_schema.__name__ == "Answer"
    finally:
        reset_runtime()


@pytest.mark.integration
def test_compile_rejects_inline_output_schema_missing_properties_wrapper(tmp_path: Path) -> None:
    """Unlike a bad dotted-path contract (deferred to build time, see
    test_build_fails_on_bad_contract_path below), a malformed inline schema is a pure
    structural error with no external dependency — it must fail at ``abt compile``."""
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    (tmp_path / "few_shots").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "turkey_expert.md").write_text(
        """---
description: Answers questions about Turkey.
output_schema:
  is_hard_question:
    type: boolean
    description: Whether the question is considered hard or complex.
  answer:
    type: string
    description: The answer to the question about Turkey.
---

Answer the question.
""",
        encoding="utf-8",
    )
    with pytest.raises(CompilationError, match="zero fields"):
        compile_manifest(tmp_path)


@pytest.mark.integration
def test_compile_rejects_inline_output_schema_property_shadowing_pydantic_kwarg(tmp_path: Path) -> None:
    """A property named after a pydantic model kwarg (e.g. ``model_config``) makes
    ``create_model`` raise TypeError, not ValueError — this must still surface as a
    clean CompilationError at compile time, not an unhandled traceback."""
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    (tmp_path / "few_shots").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "shadowed.md").write_text(
        """---
description: Agent with a property name that shadows a pydantic kwarg.
output_schema:
  properties:
    model_config:
      type: string
    answer:
      type: string
---

Answer the question.
""",
        encoding="utf-8",
    )
    with pytest.raises(CompilationError, match="invalid output_schema"):
        compile_manifest(tmp_path)


@pytest.mark.integration
def test_compile_fails_on_bad_contract_path(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    (tmp_path / "few_shots").mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "bad.md").write_text(
        """---
description: Bad contract ref.
output_schema: missing.Mod
---

x
""",
        encoding="utf-8",
    )
    (tmp_path / "contracts").mkdir()
    ctx = ProjectContext.from_root(tmp_path)
    ctx.apply_env()
    with pytest.raises(CompilationError, match="invalid output_schema 'missing.Mod': Contract module not found"):
        compile_manifest(tmp_path)
