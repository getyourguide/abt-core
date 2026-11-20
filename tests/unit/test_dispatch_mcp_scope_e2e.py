"""Regression test: ``abt dispatch -s <workflow>`` must only validate the MCP
sources the dispatched workflow's agents actually reference — not every MCP source registered
in the project.

Exercises the real code path used by ``abt dispatch``: :func:`_sync_prepare_dispatch`
(``src/abt/runner/preparation.py``), unmocked, against a temporary project fixture with two
registered MCP sources where only one is referenced by the dispatched workflow's agents. Before
the fix, ``compile_selector`` was always ``None`` for a workflow dispatch, so
``run_mcp_validation_phase`` (``src/abt/artifacts/compile_workflow/phase_mcp_validation.py``)
would resolve *every* registered source — including one whose declared env var is unset here,
reproducing the exact ``E_RUNTIME`` failure from the issue.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from abt.runner.cli_args import RunnerInvokeOptions
from abt.runner.preparation import _sync_prepare_dispatch

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated", "abt_project_dirs")

_UNSET_ENV_VAR = "DISPATCH_MCP_SCOPE_256_UNSET_TOKEN"


def _write_mcp_source(root: Path, name: str, *, env_var: str | None) -> None:
    mcps_dir = root / "mcps"
    mcps_dir.mkdir(parents=True, exist_ok=True)
    if env_var is not None:
        auth = f"Bearer {{{{ env_var('{env_var}') }}}}"
    else:
        auth = "Bearer static-token-not-a-secret"
    config = {"type": "http", "url": f"https://example.invalid/{name}", "headers": {"Authorization": auth}}
    (mcps_dir / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")


def _write_agent(root: Path, name: str, *, tools: list[str]) -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm = {"description": f"desc for {name}", "tools": tools}
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + f"You are {name}."
    (agents_dir / f"{name}.md").write_text(text, encoding="utf-8")


def _write_workflow(root: Path, name: str, steps: list[str]) -> None:
    workflows_dir = root / "workflows"
    workflows_dir.mkdir(parents=True, exist_ok=True)
    (workflows_dir / f"{name}.yaml").write_text(f"steps: {steps!r}\n", encoding="utf-8")


def _build_two_source_project(root: Path) -> None:
    """Two registered MCP sources (``genie`` needs an unset env var, ``montecarlo`` needs
    none), two agents each referencing exactly one source, and a workflow that only reaches
    the ``montecarlo`` agent — mirrors the reported repro almost verbatim."""
    _write_mcp_source(root, "genie", env_var=_UNSET_ENV_VAR)
    _write_mcp_source(root, "montecarlo", env_var=None)
    _write_agent(root, "uses_genie", tools=["genie__ask"])
    _write_agent(root, "uses_montecarlo", tools=["montecarlo__get_table"])
    _write_workflow(root, "flow", ["uses_montecarlo"])


def test_dispatch_scopes_mcp_validation_to_workflow_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``abt dispatch -s flow`` only reaches ``montecarlo`` — ``genie``'s unresolved env var must
    never even be looked at, and ``validate_sources_lax`` must be called with exactly the
    ``montecarlo`` source instead of every registered source."""
    monkeypatch.delenv(_UNSET_ENV_VAR, raising=False)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    _build_two_source_project(tmp_path)

    from abt.mcps.registry import mcp_registry

    seen_only: list[frozenset[str] | None] = []
    original_validate = mcp_registry.validate_sources_lax

    def _spy(*, only=None):
        seen_only.append(only)
        return original_validate(only=only)

    monkeypatch.setattr(mcp_registry, "validate_sources_lax", _spy)

    opts = RunnerInvokeOptions(command="dispatch", project_root=str(tmp_path), select="flow")

    # Must not raise: if `genie` were validated, its unset env var would blow up exactly like
    # the reported failure ("environment variable '...' is not set and no default was given").
    prep = _sync_prepare_dispatch(opts, manifest_override=None)

    assert prep.workflow_name == "flow"
    assert seen_only, "run_mcp_validation_phase never called validate_sources_lax"
    assert seen_only[-1] == frozenset({"montecarlo"}), (
        f"expected MCP validation scoped to just 'montecarlo', got {seen_only[-1]!r}"
    )


def test_dispatch_would_fail_without_scoping_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: confirms the fixture actually reproduces the failure when validation
    is NOT scoped (``compile_selector=None``, the pre-fix behavior) — i.e. this fixture is not
    accidentally safe regardless of scoping."""
    monkeypatch.delenv(_UNSET_ENV_VAR, raising=False)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    _build_two_source_project(tmp_path)

    from abt.artifacts import compile_manifest

    with pytest.raises(ValueError, match="genie"):
        compile_manifest(tmp_path, compile_selector=None, live=True)
