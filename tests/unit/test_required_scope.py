"""Unit tests for :mod:`abt.artifacts.compile_workflow.required_scope`."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts.compile_workflow.required_scope import (
    RequiredScope,
    required_credential_namespaces,
    required_mcp_source_names,
    required_scope_from_manifest,
)
from abt.artifacts.models import SCHEMA_VERSION, AgentResource, ManifestMetadata, WritableManifest
from abt.runtime.agent_node import AgentNode


def _agent(name: str, *, tools: list[str] | None = None) -> AgentNode:
    return AgentNode(
        name=name,
        description="Long enough description for validation.",
        system_prompt="You are helpful.",
        agent_dir=Path("/tmp/agents"),
        source_path=Path(f"agents/{name}.md"),
        tools=list(tools or []),
    )


def _agent_resource(name: str, *, tools: list[str] | None = None) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="Long enough description for validation.",
        system_prompt="You are helpful.",
        runtime_system_prompt="You are helpful.",
        source_path=f"agents/{name}.md",
        tools=list(tools or []),
    )


def _manifest(agents: dict[str, AgentResource]) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            schema_version=SCHEMA_VERSION,
            generated_at="2020-01-01T00:00:00+00:00",
            invocation_id="00000000-0000-0000-0000-000000000000",
            project_name="t",
        ),
        agents=agents,
        parent_map={k: [] for k in agents},
        child_map={k: [] for k in agents},
        skills=[],
        mcps=[],
        workflows={},
    )


def test_required_mcp_source_names_none_selector_means_everything() -> None:
    assert required_mcp_source_names({}, None, ["github"]) is None


def test_required_mcp_source_names_scopes_to_selected_agents_tools() -> None:
    nodes = {
        "a": _agent("a", tools=["github__search_code"]),
        "b": _agent("b", tools=["slack__post_message"]),
    }
    assert required_mcp_source_names(nodes, ["a"], ["github", "slack"]) == frozenset({"github"})


def test_required_mcp_source_names_ignores_non_mcp_tool_prefixes() -> None:
    """A package-shorthand tool (not a registered MCP source) is not included."""
    nodes = {"a": _agent("a", tools=["atlassian__search_page"])}
    assert required_mcp_source_names(nodes, ["a"], ["github"]) == frozenset()


def test_required_mcp_source_names_empty_selection_means_nothing_required() -> None:
    """An empty (but not ``None``) selector — the whole closure resolved to zero agents — needs nothing."""
    nodes = {"a": _agent("a", tools=["github__search_code"])}
    assert required_mcp_source_names(nodes, frozenset(), ["github"]) == frozenset()


def test_required_credential_namespaces_none_selector_means_everything() -> None:
    assert required_credential_namespaces({}, None, package_shorthands=["atlassian"]) is None


def test_required_credential_namespaces_scopes_to_package_shorthand_tools() -> None:
    nodes = {
        "a": _agent("a", tools=["atlassian__search_page"]),
        "b": _agent("b", tools=["slack__post_message"]),
    }
    out = required_credential_namespaces(nodes, ["a"], package_shorthands=["atlassian", "slack"])
    assert out == frozenset({"atlassian"})


def test_required_credential_namespaces_ignores_mcp_tool_prefixes() -> None:
    """An MCP source tool spec isn't a package shorthand — no credentials namespace from it."""
    nodes = {"a": _agent("a", tools=["github__search_code"])}
    assert required_credential_namespaces(nodes, ["a"], package_shorthands=["atlassian"]) == frozenset()


def test_required_credential_namespaces_unrelated_agent_not_scoped_in() -> None:
    nodes = {
        "a": _agent("a", tools=[]),
        "b": _agent("b", tools=["atlassian__search_page"]),
    }
    assert required_credential_namespaces(nodes, ["a"], package_shorthands=["atlassian"]) == frozenset()


def test_required_scope_from_manifest_scopes_to_manifests_own_agents(tmp_path: Path) -> None:
    """An already-narrowed (post-selector) manifest's agents ARE the scope — no ``None`` case.

    ``tmp_path`` has no installed package catalogs, so "atlassian" isn't recognized as a
    package shorthand here (that mapping is exercised by required_credential_namespaces'
    own unit tests above) — this just checks the manifest-driven plumbing doesn't blow up
    and correctly finds zero registered MCP sources.
    """
    manifest = _manifest({"a": _agent_resource("a", tools=["atlassian__search_page"])})
    scope = required_scope_from_manifest(manifest, tmp_path)
    assert scope.credential_namespaces == frozenset()
    assert scope.mcp_source_names == frozenset()


def test_required_scope_from_manifest_empty_manifest_needs_nothing(tmp_path: Path) -> None:
    manifest = _manifest({})
    scope = required_scope_from_manifest(manifest, tmp_path)
    assert scope.credential_namespaces == frozenset()
    assert scope.mcp_source_names == frozenset()


def test_required_scope_from_manifest_agent_names_narrows_below_full_manifest(tmp_path: Path, monkeypatch) -> None:
    """A caller holding a whole-project manifest (e.g. ``abt watch``'s long-lived process)
    can still scope to just the one agent it's about to invoke, via ``agent_names=``."""
    from abt.mcps.registry import mcp_registry

    monkeypatch.setattr(type(mcp_registry), "source_names", property(lambda self: ["github", "slack"]))
    manifest = _manifest(
        {
            "a": _agent_resource("a", tools=["github__search_code"]),
            "b": _agent_resource("b", tools=["slack__post_message"]),
        }
    )
    scope = required_scope_from_manifest(manifest, tmp_path, agent_names=["a"])
    assert scope.mcp_source_names == frozenset({"github"})

    full_scope = required_scope_from_manifest(manifest, tmp_path)
    assert full_scope.mcp_source_names == frozenset({"github", "slack"})


def test_required_scope_from_manifest_skips_not_compiled_agents(tmp_path: Path, monkeypatch) -> None:
    """A selector-scoped compile keeps unrelated agents as not-compiled stubs; their tools
    must not pull unrelated MCP sources (and their secrets) into the run's required scope."""
    from abt.mcps.registry import mcp_registry

    monkeypatch.setattr(type(mcp_registry), "source_names", property(lambda self: ["github", "slack"]))
    stub = _agent_resource("b", tools=["slack__post_message"]).model_copy(update={"compiled": False})
    manifest = _manifest({"a": _agent_resource("a", tools=["github__search_code"]), "b": stub})
    assert required_scope_from_manifest(manifest, tmp_path).mcp_source_names == frozenset({"github"})


def test_safe_warns_when_a_selector_falls_back_to_unscoped(caplog: pytest.LogCaptureFixture) -> None:
    """Fail-open is deliberate, but silent fail-open makes the failure unreportable: the user
    sees an unrelated MCP source fail with no clue why scoping did not apply."""
    from abt.artifacts.compile_workflow.required_scope import _UNSCOPED, _safe

    def boom() -> RequiredScope:
        raise RuntimeError("bad selector")

    with caplog.at_level("WARNING", logger="abt.artifacts.compile_workflow.required_scope"):
        result = _safe(boom, what="selector='flow'", selector_present=True)

    assert result == _UNSCOPED
    assert "bad selector" in caplog.text
    assert "selector='flow'" in caplog.text


def test_safe_stays_quiet_when_the_selector_itself_is_invalid(caplog: pytest.LogCaptureFixture) -> None:
    """F3: a plain `ValueError` here (unknown agent/workflow name, a `tag:`/`workflow:` sigil
    used on the wrong path, ...) means the selector is structurally invalid — the real compile
    that follows re-runs the identical structural parse and will raise the very same error, so
    the command is about to abort with its own clean message anyway. Nothing is actually
    "falling back" to unscoped validation in that case, so warning about it ahead of the real
    error is just noise (`abt run -s <a-workflow-name>` / `abt dispatch -s <unknown-name>`)."""
    from abt.artifacts.compile_workflow.required_scope import _NOTHING_REQUIRED, _safe

    def boom() -> RequiredScope:
        raise ValueError("Unknown agent in selector 'flow': 'flow'.")

    with caplog.at_level("WARNING", logger="abt.artifacts.compile_workflow.required_scope"):
        result = _safe(boom, what="selector='flow'", selector_present=True)

    # Unscoped would resolve every env_var() first and report an unset API key instead of the selector error.
    assert result == _NOTHING_REQUIRED
    assert [r for r in caplog.records if r.name == "abt.artifacts.compile_workflow.required_scope"] == []


def test_safe_requires_nothing_when_the_project_is_invalid() -> None:
    """A broken workflow edge reaches here as an ``AbtError``; the real compile reports it, not an unset API key."""
    from abt.artifacts.compile_workflow.required_scope import _NOTHING_REQUIRED, _safe
    from abt.exceptions import ManifestError

    def boom() -> RequiredScope:
        raise ManifestError("edge references unknown agent 'x'")

    assert _safe(boom, what="selector='a'", selector_present=True) == _NOTHING_REQUIRED


def test_safe_falls_back_to_unscoped_for_a_project_error_without_a_selector() -> None:
    """Only a bad selector means nothing is required; with no selector the whole-project fallback stays."""
    from abt.artifacts.compile_workflow.required_scope import _UNSCOPED, _safe
    from abt.exceptions import ManifestError

    def boom() -> RequiredScope:
        raise ManifestError("edge references unknown agent 'x'")

    assert _safe(boom, what="from manifest") == _UNSCOPED


def test_safe_stays_quiet_without_a_selector(caplog: pytest.LogCaptureFixture) -> None:
    """A whole-project compile has no selector, so unscoped is the correct answer, not a fallback."""
    from abt.artifacts.compile_workflow.required_scope import _UNSCOPED, _safe

    def boom() -> RequiredScope:
        raise RuntimeError("bad")

    with caplog.at_level("WARNING", logger="abt.artifacts.compile_workflow.required_scope"):
        result = _safe(boom, what="from manifest")

    assert result == _UNSCOPED
    # Scoped to this module's own records: asserting on the whole capture stream would make
    # any unrelated WARNING from any logger fail this test.
    assert [r for r in caplog.records if r.name == "abt.artifacts.compile_workflow.required_scope"] == []


@pytest.mark.usefixtures("mcp_registry_isolated")
def test_scope_pre_pass_renders_abt_yaml_with_the_same_cli_vars_as_the_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.artifacts.compile_workflow import phase_discovery
    from abt.artifacts.compile_workflow.required_scope import compute_required_scope_for_selector
    from abt.artifacts.compile_workflow.types import CompileRequest

    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    seen: list[object] = []
    real_discovery = phase_discovery.run_discovery_phase

    def record(request: CompileRequest) -> object:
        seen.append(request.cli_vars)
        return real_discovery(request)

    monkeypatch.setattr(phase_discovery, "run_discovery_phase", record)
    # Unwrapped on purpose: the safe variant would swallow a rendering failure and the test would still pass.
    compute_required_scope_for_selector(tmp_path, None, cli_vars={"REGION": "eu"})

    assert seen == [{"REGION": "eu"}]


@pytest.mark.usefixtures("mcp_registry_isolated")
def test_compute_required_scope_for_selector_scopes_to_the_selected_agent(tmp_path: Path) -> None:
    """Called directly (no ``_safe`` wrapper): a crash here silently un-scopes every run."""
    from abt.artifacts.compile_workflow.required_scope import compute_required_scope_for_selector

    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    agents = tmp_path / "agents"
    agents.mkdir()
    for name, tool in (("a", "src_a__x"), ("b", "src_b__y")):
        (agents / f"{name}.md").write_text(
            f"---\ndescription: Long enough description.\ntools: [{tool}]\n---\nhi\n", encoding="utf-8"
        )
    mcps = tmp_path / "mcps"
    mcps.mkdir()
    for src in ("src_a", "src_b"):
        (mcps / f"{src}.json").write_text('{"type": "http", "url": "https://example.invalid/mcp"}', encoding="utf-8")

    scope = compute_required_scope_for_selector(tmp_path, "a")

    assert scope.mcp_source_names == frozenset({"src_a"})
    assert scope.credential_namespaces == frozenset()
