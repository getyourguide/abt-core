"""Selective compile: lazy context resolution when ``compile_selector`` (CLI ``-s``) is set."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from abt.artifacts import compile_manifest
from abt.commands.compile import compile_project
from abt.exceptions import EnvVarResolutionError

pytestmark = [
    pytest.mark.usefixtures("mcp_registry_isolated"),
    pytest.mark.xdist_group("compile_selective"),
]


def _write_agent(
    root: Path,
    filename: str,
    *,
    description: str = "desc",
    body: str | None = None,
    needs: list[str] | None = None,
) -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm: dict = {"description": description}
    if needs is not None:
        fm["subagents"] = needs
    stem = Path(filename).stem
    body_text = body if body is not None else f"You are {stem}"
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body_text
    (agents_dir / filename).write_text(text)


def _write_workflow(root: Path, name: str, steps: list[str]) -> None:
    workflows_dir = root / "workflows"
    workflows_dir.mkdir(parents=True, exist_ok=True)
    (workflows_dir / f"{name}.yaml").write_text(f"steps: {steps!r}\n", encoding="utf-8")


def test_compile_manifest_bare_selector_always_full_closure(tmp_path: Path) -> None:
    """A bare ``-s`` name is the whole story — it always
    compiles the agent plus its full closure."""
    _write_agent(tmp_path, "alpha.md", body="You are a.")
    _write_agent(tmp_path, "beta.md", body="You are b. Delegates to `alpha`.", needs=["alpha"])
    _write_agent(tmp_path, "gamma.md", body="You are g. Delegates to `beta`.", needs=["beta"])
    full = compile_manifest(tmp_path)
    assert set(full.agents) == {"alpha", "beta", "gamma"}

    scoped = compile_manifest(tmp_path, compile_selector="gamma")
    assert set(scoped.agents) == {"gamma", "beta", "alpha"}


def test_selective_compile_skips_context_only_used_by_other_agent(tmp_path: Path) -> None:
    _write_agent(tmp_path, "alpha.md", body="You are alpha with no context.")
    _write_agent(
        tmp_path,
        "beta.md",
        body="You are beta.\n\n{{ context.local('for_beta') }}",
    )
    ctx = tmp_path / "context"
    ctx.mkdir(parents=True)
    (ctx / "for_beta.md").write_text("# Only for beta\n", encoding="utf-8")

    full = compile_manifest(tmp_path)
    sel = compile_manifest(tmp_path, compile_selector="alpha")

    assert {c.name for c in full.contexts} == {"for_beta"}
    assert sel.contexts == []
    assert set(sel.agents) == {"alpha", "beta"}
    assert not sel.agents["beta"].compiled
    assert (sel.agents["alpha"].system_prompt or "").strip()


def test_selective_compile_skips_external_resolve_for_unselected_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """External context for another agent must not go through resolve when compiling a different -s scope."""
    _write_agent(tmp_path, "plain.md", body="You are plain with no context.")
    _write_agent(
        tmp_path,
        "external_user.md",
        body='Uses wiki.\n\n{{ context.confluence("wiki", page_id="1", space="X") }}',
    )

    from abt.context.resolver import ContextRef
    from abt.context.resolver import resolve_context_content as real_resolve

    calls: list[str] = []

    def tracking(ref: ContextRef, project_root: Path, **kwargs: object) -> str:
        calls.append(ref.provider)
        return real_resolve(ref, project_root, **kwargs)

    monkeypatch.setattr("abt.context.resolver.resolve_context_content", tracking)

    calls.clear()
    compile_manifest(tmp_path, compile_selector="plain")
    assert calls == []

    calls.clear()
    compile_manifest(tmp_path)
    assert "confluence" in calls


def test_selective_compile_llm_rewrite_transformer_prompt_pulls_context(tmp_path: Path) -> None:
    """``llm_rewrite`` transformer prompt stems extend selective prompt rendering."""
    (tmp_path / "agents").mkdir(parents=True, exist_ok=True)
    (tmp_path / "agents" / "solo.md").write_text(
        "---\ndescription: desc\ntransformers: [rewrite]\n---\n\nYou are solo with no context.",
        encoding="utf-8",
    )
    _write_agent(tmp_path, "other.md", body="You are other with no context.")
    transformers_dir = tmp_path / "transformers"
    transformers_dir.mkdir(parents=True)
    (transformers_dir / "rewrite.yaml").write_text(
        yaml.safe_dump({"name": "rewrite", "type": "llm_rewrite", "prompt": "rewrite_task"}, sort_keys=False),
        encoding="utf-8",
    )
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir(parents=True)
    (prompts_dir / "rewrite_task.md").write_text(
        "Rewrite\n\n{{ context.local('from_transformer_prompt') }}\n",
        encoding="utf-8",
    )
    (prompts_dir / "solo_task.md").write_text("Hello solo", encoding="utf-8")
    ctx = tmp_path / "context"
    ctx.mkdir(parents=True)
    (ctx / "from_transformer_prompt.md").write_text("# Via transformer prompt\n", encoding="utf-8")

    without = compile_manifest(tmp_path, compile_selector="other")
    assert without.contexts == []

    with_transformer = compile_manifest(tmp_path, compile_selector="solo")
    names = {c.name for c in with_transformer.contexts}
    assert names == {"from_transformer_prompt"}
    rewrite = with_transformer.prompts["rewrite_task"]
    assert "Via transformer prompt" in (rewrite.compiled_content or "")


def test_selective_compile_transitive_local_context(tmp_path: Path) -> None:
    _write_agent(
        tmp_path,
        "root.md",
        body="You are root.\n\n{{ context.local('outer') }}",
    )
    ctx = tmp_path / "context"
    ctx.mkdir(parents=True)
    (ctx / "outer.md").write_text("Outer\n\n{{ context.local('inner') }}", encoding="utf-8")
    (ctx / "inner.md").write_text("Inner body", encoding="utf-8")

    sel = compile_manifest(tmp_path, compile_selector="root")
    assert set(sel.agents) == {"root"}
    names = {c.name for c in sel.contexts}
    assert names == {"outer", "inner"}
    assert "Inner body" in next(c.content for c in sel.contexts if c.name == "inner")


def test_compile_selector_accepts_a_workflow_sigil(tmp_path: Path) -> None:
    """A ``workflow:<name>`` selector compiles the union of its nodes' closures — every node
    plus each node's own upstream closure — and nothing else."""
    _write_agent(tmp_path, "shared.md", body="You are shared.")
    _write_agent(tmp_path, "one.md", body="You are one. Delegates to `shared`.", needs=["shared"])
    _write_agent(tmp_path, "two.md", body="You are two.")
    _write_agent(tmp_path, "unrelated.md", body="You are unrelated.")
    _write_workflow(tmp_path, "flow", ["one", "two"])

    scoped = compile_manifest(tmp_path, compile_selector="workflow:flow")

    assert set(scoped.agents) == {"one", "two", "shared", "unrelated"}
    assert {n for n, ar in scoped.agents.items() if ar.compiled} == {"one", "two", "shared"}
    assert not scoped.agents["unrelated"].compiled


def test_compile_selector_workflow_manifest_still_resolves_its_own_workflow(tmp_path: Path) -> None:
    """The narrowed manifest must still be able to run the workflow that produced it;
    all workflows are retained in the artifact regardless of agent selection."""
    from abt.selector import resolve_workflow_selection

    _write_agent(tmp_path, "one.md", body="You are one.")
    _write_agent(tmp_path, "unrelated.md", body="You are unrelated.")
    _write_workflow(tmp_path, "flow", ["one"])
    _write_workflow(tmp_path, "other", ["unrelated"])

    scoped = compile_manifest(tmp_path, compile_selector="workflow:flow")

    assert resolve_workflow_selection(scoped, "flow").name == "flow"
    assert set(scoped.workflows) == {"flow", "other"}


def test_bare_selector_is_an_agent_selector_when_a_workflow_shares_the_name(tmp_path: Path) -> None:
    """Regression: names are unique only *within* each kind, so ``agents/foo.md`` and
    ``workflows/foo.yaml`` can coexist. A BARE compile selector is always an agent selector —
    that is exactly what keeps ``abt run -s foo`` running the agent (``abt run`` prefers the
    agent, the mirror of dispatch preferring the workflow). Inferring the kind from the bare
    string instead made ``abt run -s foo`` compile the workflow's closure and then die in
    ``resolve_selection`` with "'foo' is a workflow, not an agent"."""
    from abt.selector import resolve_selection

    _write_agent(tmp_path, "foo.md", body="You are foo.")
    _write_agent(tmp_path, "bar.md", body="You are bar.")
    _write_workflow(tmp_path, "foo", ["bar"])

    scoped = compile_manifest(tmp_path, compile_selector="foo")

    # The agent closure of `foo`, not the workflow's (which would be `bar`).
    assert set(scoped.agents) == {"foo", "bar"}
    assert scoped.agents["foo"].compiled
    assert not scoped.agents["bar"].compiled
    assert resolve_selection(scoped, "foo").name == "foo"


def test_workflow_sigil_selects_the_workflow_when_an_agent_shares_the_name(tmp_path: Path) -> None:
    """The other half of the same collision: ``abt dispatch -s foo`` threads ``workflow:foo``, so
    it compiles the workflow's node closure even though an agent ``foo`` also exists."""
    from abt.selector import resolve_workflow_selection

    _write_agent(tmp_path, "foo.md", body="You are foo.")
    _write_agent(tmp_path, "bar.md", body="You are bar.")
    _write_workflow(tmp_path, "foo", ["bar"])

    scoped = compile_manifest(tmp_path, compile_selector="workflow:foo")

    assert set(scoped.agents) == {"foo", "bar"}
    assert scoped.agents["bar"].compiled
    assert not scoped.agents["foo"].compiled
    assert resolve_workflow_selection(scoped, "foo").name == "foo"


def test_workflow_sigil_with_an_unknown_name_names_the_workflow_namespace(tmp_path: Path) -> None:
    """An unknown ``workflow:<name>`` must not fall through to the agent path's
    "Unknown agent in selector" — it names the namespace it was actually looking in."""
    _write_agent(tmp_path, "solo.md", body="You are solo.")
    _write_workflow(tmp_path, "flow", ["solo"])

    with pytest.raises(ValueError, match="Unknown workflow in selector 'workflow:nope'"):
        compile_manifest(tmp_path, compile_selector="workflow:nope")


def test_workflow_sigil_requires_a_name(tmp_path: Path) -> None:
    _write_agent(tmp_path, "solo.md", body="You are solo.")

    with pytest.raises(ValueError, match="non-empty workflow name"):
        compile_manifest(tmp_path, compile_selector="workflow:")


def test_compile_selector_agentless_workflow_scopes_to_nothing(tmp_path: Path) -> None:
    """`workflow_agent_names()` excludes START/END and literal `respond:` terminals, so a
    workflow can resolve to zero agents. That workflow needs NO MCP sources at all, so the
    selection must be empty-but-not-``None`` — returning ``None`` here would mean "no selector,
    validate everything", re-opening the unscoped behavior for exactly this workflow shape."""
    from abt.artifacts.compile_workflow.phase_selective import _build_selective_compile_consumers
    from abt.workflows import WorkflowResource
    from abt.workflows.schema import PlainEdge

    empty = WorkflowResource(
        unique_id="workflow.t.empty",
        name="empty",
        edges=(PlainEdge(source="START", target="END"),),
        source_path="workflows/empty.yaml",
    )

    consumers, closure = _build_selective_compile_consumers(
        nodes={},
        parent_map={},
        compile_selector="workflow:empty",
        workflow_resources={"empty": empty},
    )

    assert consumers == set()
    assert consumers is not None
    assert closure == frozenset()


def test_workflow_selector_only_scans_context_for_real_agents() -> None:
    """A workflow lists sources, exposures and transformers beside its agents. Only agents are context consumers:
    an ``agent:<name>`` key for anything else makes the context scan warn about an "unknown agent" on a healthy run."""
    from abt.artifacts.compile_workflow.phase_selective import _build_selective_compile_consumers
    from abt.workflows import WorkflowResource
    from abt.workflows.schema import PlainEdge

    flow = WorkflowResource(
        unique_id="workflow.t.flow",
        name="flow",
        edges=(
            PlainEdge(source="START", target="solo"),
            PlainEdge(source="solo", target="pagerduty"),
            PlainEdge(source="pagerduty", target="END"),
        ),
        source_path="workflows/flow.yaml",
    )

    consumers, _ = _build_selective_compile_consumers(
        nodes={"solo": object()},
        parent_map={"solo": [], "pagerduty": ["solo"]},
        compile_selector="workflow:flow",
        workflow_resources={"flow": flow},
    )

    assert consumers == {"agent:solo"}


def test_compile_selector_agentless_workflow_does_not_validate_unrelated_mcp_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: dispatching a workflow built only from START/END must
    validate NO MCP sources — not "fall back to everything" — so an unrelated, unconfigured
    source's unset env var must never even be looked at."""
    unset_env_var = "COMPILE_SELECTIVE_AGENTLESS_UNSET_TOKEN"
    monkeypatch.delenv(unset_env_var, raising=False)

    mcps_dir = tmp_path / "mcps"
    mcps_dir.mkdir(parents=True)
    config = {
        "type": "http",
        "url": "https://example.invalid/genie",
        "headers": {"Authorization": f"Bearer {{{{ env_var('{unset_env_var}') }}}}"},
    }
    (mcps_dir / "genie.json").write_text(json.dumps(config), encoding="utf-8")

    (tmp_path / "agents").mkdir(parents=True, exist_ok=True)
    (tmp_path / "agents" / "uses_genie.md").write_text(
        "---\ndescription: desc\ntools: [genie__ask]\n---\n\nYou are uses_genie.",
        encoding="utf-8",
    )
    # `edges:` (not `steps:`) so the workflow can be built from just START/END, with no agent
    # nodes at all — exactly the shape that resolves to an empty agent closure.
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir(parents=True, exist_ok=True)
    (workflows_dir / "empty.yaml").write_text(
        yaml.safe_dump({"edges": [["START", "END"]]}),
        encoding="utf-8",
    )

    # Must not raise: the 'empty' workflow references no agents, so it needs none of
    # 'genie' — if scope fell back to "everything" this would blow up on the unset env var.
    scoped = compile_manifest(tmp_path, compile_selector="workflow:empty")

    # The manifest is never narrowed by selection regardless of this workflow's
    # empty agent closure — the load-bearing assertion above is that MCP validation didn't
    # trip on the unrelated 'genie' source.
    assert "uses_genie" in scoped.agents


def test_selective_compile_keeps_every_agent_in_the_manifest(tmp_path: Path) -> None:
    """dbt invariant: `-s` decides what is compiled, never what is in the artifact."""
    _write_agent(tmp_path, "alpha.md", body="You are alpha.")
    _write_agent(tmp_path, "beta.md", body="You are beta.")

    manifest = compile_manifest(tmp_path, compile_selector="alpha")

    assert set(manifest.agents) == {"alpha", "beta"}
    assert manifest.agents["alpha"].compiled is True
    assert manifest.agents["alpha"].system_prompt != ""
    assert manifest.agents["beta"].compiled is False
    assert manifest.agents["beta"].system_prompt == ""
    assert manifest.agents["beta"].raw_system_prompt != ""  # raw body always survives
    assert manifest.fully_compiled is False


def test_selective_compile_keeps_the_delegation_closure_compiled(tmp_path: Path) -> None:
    """Everything a compiled agent can activate is itself compiled — the invariant every guard rests on."""
    _write_agent(tmp_path, "helper.md", body="You are helper.")
    _write_agent(tmp_path, "alpha.md", body="You are alpha.", needs=["helper"])
    _write_agent(tmp_path, "beta.md", body="You are beta.")

    manifest = compile_manifest(tmp_path, compile_selector="alpha")

    assert manifest.agents["alpha"].is_runnable
    assert manifest.agents["helper"].is_runnable
    assert not manifest.agents["beta"].is_runnable


def _write_prompt(root: Path, name: str, body: str) -> None:
    prompts_dir = root / "prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    (prompts_dir / f"{name}.md").write_text(body, encoding="utf-8")


def test_workflow_selector_renders_prompt_node_templates(tmp_path: Path) -> None:
    """A prompt NODE's ``var()`` must render under a ``workflow:<name>`` selector.

    Regression: ``workflow_agent_names`` returns every non-sentinel node, so a prompt node
    landed in the consumers set as ``agent:<name>`` — a key ``_compile_prompt_contents`` never
    looks for. It therefore kept its RAW body as ``compiled_content`` and every ``var()`` /
    ``context()`` in it reached the model as literal Jinja, so every ``abt dispatch -s <workflow>``
    shipped unrendered prompt nodes.
    """
    _write_agent(tmp_path, "worker.md")
    _write_prompt(tmp_path, "task", "Event: {{ var('trigger_kind', '') }}\n")
    _write_workflow(tmp_path, "flow", ["task", "worker"])
    (tmp_path / "vars.yaml").write_text("trigger_kind: reaction_added\n", encoding="utf-8")

    scoped = compile_manifest(tmp_path, compile_selector="workflow:flow")

    compiled = scoped.prompts["task"].compiled_content or ""
    assert "reaction_added" in compiled, f"prompt node left unrendered: {compiled!r}"
    assert "{{" not in compiled, f"raw Jinja survived into the prompt: {compiled!r}"


def test_workflow_selector_renders_prompts_in_agentless_workflow(tmp_path: Path) -> None:
    """The agent-less early return must still select the workflow's prompts."""
    _write_prompt(tmp_path, "only_task", "Event: {{ var('trigger_kind', '') }}\n")
    (tmp_path / "workflows").mkdir(parents=True, exist_ok=True)
    (tmp_path / "workflows" / "bare.yaml").write_text(
        "edges:\n  - [START, only_task]\n  - [only_task, END]\n", encoding="utf-8"
    )
    (tmp_path / "vars.yaml").write_text("trigger_kind: reaction_added\n", encoding="utf-8")

    scoped = compile_manifest(tmp_path, compile_selector="workflow:bare")

    compiled = scoped.prompts["only_task"].compiled_content or ""
    assert "reaction_added" in compiled, f"prompt node left unrendered: {compiled!r}"


def test_full_compile_does_not_require_unset_credential_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole-project compile never calls a model, so an unset ``env_var()`` in an unused
    provider's credentials (e.g. the starter ``anthropic`` profile) must not fail it."""
    unset_env_var = "COMPILE_SELECTIVE_UNUSED_PROVIDER_KEY"
    monkeypatch.delenv(unset_env_var, raising=False)
    (tmp_path / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "example:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: anthropic:claude-haiku-4-5\n"
        "      credentials:\n"
        "        anthropic:\n"
        f"          api_key: \"{{{{ env_var('{unset_env_var}') }}}}\"\n",
        encoding="utf-8",
    )
    _write_agent(tmp_path, "alpha.md", body="You are alpha.")

    manifest = compile_project(tmp_path, write_manifest_file=False, use_partial_parse=False)

    assert "alpha" in manifest.agents


def test_full_compile_still_requires_unset_env_block_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only ``credentials:`` is relaxed for a whole-project compile; an unset ``env:`` entry still fails it."""
    unset_env_var = "COMPILE_SELECTIVE_UNSET_ENV_BLOCK_VAR"
    monkeypatch.delenv(unset_env_var, raising=False)
    (tmp_path / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "example:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: anthropic:claude-haiku-4-5\n"
        "      env:\n"
        f"        UNSET_ENV_BLOCK: \"{{{{ env_var('{unset_env_var}') }}}}\"\n",
        encoding="utf-8",
    )
    _write_agent(tmp_path, "alpha.md", body="You are alpha.")

    with pytest.raises(EnvVarResolutionError, match=unset_env_var):
        compile_project(tmp_path, write_manifest_file=False, use_partial_parse=False)
