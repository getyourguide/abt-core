"""Unit tests for ``abt doctor`` static rules and engine."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from abt.artifacts.models import (
    SCHEMA_VERSION,
    ActivatesRef,
    AgentResource,
    ManifestMetadata,
    WritableManifest,
)
from abt.contracts import DoctorAgent
from abt.doctor.engine import DoctorEngine
from abt.doctor.extended_rules import (
    rule_aggressive_prompt_language,
    rule_circular_delegation,
    rule_confusable_subagents,
    rule_duplicate_tool_names,
    rule_high_temperature_with_tools,
    rule_thinking_budget_tokens_deprecated,
    rule_unbounded_retry_language,
)
from abt.doctor.filters import resolve_doctor_agent_names
from abt.doctor.llm_rules import (
    _parse_verdict,
    collect_deep_findings,
)
from abt.doctor.models import DoctorFinding, DoctorReport
from abt.doctor.registry import DoctorRuleContext, RuleRegistry
from abt.doctor.rules import (
    rule_access_private_dispatch_reminder,
    rule_compaction_trigger_exceeds_model_window,
    rule_context_bloat,
    rule_deep_delegation,
    rule_empty_description,
    rule_missing_guardrails,
    rule_reasoning_effort_outside_model_profile,
    rule_tool_prompt_mismatch,
)

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _ctx(project_root: Path | None = None, manifest: WritableManifest | None = None) -> DoctorRuleContext:
    root = project_root or Path(".")
    m = manifest or _manifest({})
    if project_root is not None and (project_root / "abt.yaml").is_file():
        # Rules read ``manifest.project_config``; compile it from the test's abt.yaml like a real compile.
        from abt.artifacts.models import CompiledProjectConfig
        from abt.project import ProjectConfig

        cfg = ProjectConfig.from_abt_yaml(project_root).model_dump(exclude={"handlers"})
        m = m.model_copy(update={"project_config": CompiledProjectConfig(**cfg)})
    return DoctorRuleContext(project_root=root, manifest=m, max_delegation_depth=3)


def _ar(
    *,
    name: str,
    description: str = "A sufficiently long description for tests.",
    system_prompt: str = "You are helpful. Return your final answer when done.",
    tools: list[str] | None = None,
    activates: list[ActivatesRef] | None = None,
    few_shots: list[str] | None = None,
    source_path: str = "agents/x.md",
    temperature: float = 0.2,
    tags: list[str] | None = None,
    access: str = "protected",
    group: str | None = None,
) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description=description,
        system_prompt=system_prompt,
        source_path=source_path,
        tools=tools or [],
        activates=activates or [],
        few_shots=few_shots or [],
        temperature=temperature,
        tags=list(tags or []),
        access=access,
        group=group,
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
    )


def test_rule_tool_prompt_mismatch_warns() -> None:
    r = _ar(name="a", system_prompt="You use tools wisely.", tools=["slack_post"])
    m = _manifest({"a": r})
    out = rule_tool_prompt_mismatch(r, _ctx(manifest=m))
    assert len(out) == 1
    assert out[0].rule == "tool_prompt_mismatch"


def test_rule_tool_prompt_mismatch_ok_when_name_in_prompt() -> None:
    r = _ar(name="a", system_prompt="Call slack_post when needed.", tools=["slack_post"])
    m = _manifest({"a": r})
    assert rule_tool_prompt_mismatch(r, _ctx(manifest=m)) == []


def test_rule_empty_description_warns_for_delegation_target() -> None:
    caller = _ar(name="caller", activates=[ActivatesRef(name="a")], source_path="agents/caller.md")
    target = _ar(name="a", description="short")
    out = rule_empty_description(target, _ctx(manifest=_manifest({"caller": caller, "a": target})))
    assert [f.rule for f in out] == ["empty_description"]


def test_rule_empty_description_silent_when_nothing_delegates_to_agent() -> None:
    r = _ar(name="a", description="short")
    assert rule_empty_description(r, _ctx(manifest=_manifest({"a": r}))) == []


def _model_window(monkeypatch: pytest.MonkeyPatch, *, max_input_tokens: int | None) -> None:
    from unittest.mock import MagicMock

    model = MagicMock()
    model.profile = {"max_input_tokens": max_input_tokens} if max_input_tokens else {}
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: object())
    monkeypatch.setattr("abt.llm_providers.create_model", lambda *a, **kw: model)


def test_rule_context_bloat_warns_relative_to_the_models_window(monkeypatch: pytest.MonkeyPatch) -> None:
    _model_window(monkeypatch, max_input_tokens=1_000)
    r = _ar(name="a", system_prompt="alpha beta gamma delta " * 100)
    out = rule_context_bloat(r, _ctx(manifest=_manifest({"a": r})))
    assert [(f.rule, f.severity) for f in out] == [("context_bloat", "warning")]
    assert "1,000-token" in out[0].message


def test_rule_context_bloat_scales_with_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same prompt that bloats a small window is fine on a large one (no fixed 'typical' window)."""
    _model_window(monkeypatch, max_input_tokens=1_000_000)
    r = _ar(name="a", system_prompt="alpha beta gamma delta " * 100)
    assert rule_context_bloat(r, _ctx(manifest=_manifest({"a": r}))) == []


def test_rule_context_bloat_silent_when_window_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    _model_window(monkeypatch, max_input_tokens=None)
    r = _ar(name="a", system_prompt="alpha beta gamma delta " * 100)
    assert rule_context_bloat(r, _ctx(manifest=_manifest({"a": r}))) == []


def _on_claude(resource: AgentResource, model_id: str = "claude-opus-4-7") -> AgentResource:
    return resource.model_copy(update={"model_id": model_id})


def test_rule_aggressive_prompt_language_flags_pile_of_shouted_directives() -> None:
    r = _on_claude(_ar(name="a", system_prompt="You MUST delegate. NEVER answer directly. ALWAYS be brief."))
    out = rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r})))
    assert [(f.rule, f.severity) for f in out] == [("aggressive_prompt_language", "info")]
    assert "3 shouted" in out[0].message


def test_rule_aggressive_prompt_language_flags_if_in_doubt_use_tool() -> None:
    r = _on_claude(_ar(name="a", system_prompt="If in doubt, use the search tool.", tools=["search"]))
    out = rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r})))
    assert [f.rule for f in out] == ["aggressive_prompt_language"]


def test_rule_aggressive_prompt_language_allows_a_single_emphasis() -> None:
    r = _on_claude(_ar(name="a", system_prompt="Summarize the ticket. You MUST NOT include customer emails."))
    assert rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r}))) == []


def _thinking_agent(tmp_path: Path, *, thinking: dict | None) -> AgentResource:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent for doctor unit test.\n---\n\nBody.\n", encoding="utf-8"
    )
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  tools: tools\n", encoding="utf-8")
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    return ar.model_copy(update={"model_kwargs": {"thinking": thinking} if thinking else None})


def test_rule_thinking_budget_tokens_deprecated_warns(tmp_path: Path) -> None:
    ar = _thinking_agent(tmp_path, thinking={"type": "enabled", "budget_tokens": 2000}).model_copy(
        update={"model_id": "claude-opus-4-7"}
    )
    out = rule_thinking_budget_tokens_deprecated(ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar})))
    assert [(f.rule, f.severity) for f in out] == [("thinking_budget_tokens_deprecated", "warning")]


def test_rule_thinking_budget_tokens_deprecated_ok_with_adaptive_thinking(tmp_path: Path) -> None:
    ar = _thinking_agent(tmp_path, thinking={"type": "adaptive"}).model_copy(update={"model_id": "claude-opus-4-7"})
    assert (
        rule_thinking_budget_tokens_deprecated(ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar}))) == []
    )


def test_rule_access_private_dispatch_reminder_fires_for_private_agent() -> None:
    r = _ar(name="billing-lookup", access="private", group="billing")
    out = rule_access_private_dispatch_reminder(r, _ctx(manifest=_manifest({"billing-lookup": r})))
    assert len(out) == 1
    assert out[0].rule == "access_private_dispatch_reminder"
    assert out[0].severity == "info"


def test_rule_access_private_dispatch_reminder_silent_for_protected() -> None:
    r = _ar(name="normal-agent", access="protected")
    assert rule_access_private_dispatch_reminder(r, _ctx(manifest=_manifest({"normal-agent": r}))) == []


def test_rule_deep_delegation() -> None:
    agents = {
        "a": _ar(name="a", activates=[ActivatesRef(name="b")]),
        "b": _ar(name="b", activates=[ActivatesRef(name="c")], source_path="agents/b.md"),
        "c": _ar(name="c", activates=[ActivatesRef(name="d")], source_path="agents/c.md"),
        "d": _ar(name="d", activates=[], source_path="agents/d.md"),
    }
    m = _manifest(agents)
    ctx = _ctx(manifest=m)
    assert rule_deep_delegation(agents["a"], ctx) == []
    ctx2 = DoctorRuleContext(project_root=Path("."), manifest=m, max_delegation_depth=2)
    w = rule_deep_delegation(agents["a"], ctx2)
    assert len(w) == 1
    assert w[0].rule == "deep_delegation"


def test_rule_duplicate_tool_names() -> None:
    r = _ar(name="a", tools=["x", "x"])
    m = _manifest({"a": r})
    out = rule_duplicate_tool_names(r, _ctx(manifest=m))
    assert out[0].rule == "duplicate_tool_names"


def test_rule_high_temperature_with_tools() -> None:
    r = _ar(name="a", tools=["t"], temperature=0.9)
    m = _manifest({"a": r})
    out = rule_high_temperature_with_tools(r, _ctx(manifest=m))
    assert out[0].rule == "high_temperature_with_tools"


def test_rule_circular_delegation() -> None:
    agents = {
        "a": _ar(name="a", activates=[ActivatesRef(name="b")]),
        "b": _ar(name="b", activates=[ActivatesRef(name="a")], source_path="agents/b.md"),
    }
    m = _manifest(agents)
    ctx = _ctx(manifest=m)
    wa = rule_circular_delegation(agents["a"], ctx)
    wb = rule_circular_delegation(agents["b"], ctx)
    assert wa and wb
    assert wa[0].rule == "circular_delegation"


@pytest.mark.asyncio
async def test_llm_prompt_review_ignores_reasoning_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reasoning model's thinking block must not end up in the JSON the findings are parsed from."""
    from types import SimpleNamespace

    from abt.doctor import llm_rules
    from abt.profiles.models import ProfileTarget
    from abt.project import ProjectConfig
    from abt.runtime_context import reset_runtime, set_runtime

    class _Model:
        async def ainvoke(self, _messages):
            return SimpleNamespace(
                content=[
                    {"type": "thinking", "thinking": "", "signature": "CAQSuREK"},
                    {"type": "text", "text": '{"verdict": "fail", "evidence": "", "message": "Prompt is vague."}'},
                ]
            )

    monkeypatch.setattr(llm_rules, "create_model", lambda *a, **k: _Model())
    set_runtime(ProfileTarget(type="bedrock", model_id="m", credentials={}), ProjectConfig())
    try:
        findings = await llm_rules.llm_prompt_review(_ar(name="a"), project_config=None)
    finally:
        reset_runtime()
    assert [f.message for f in findings] == [f"[{dim}] Prompt is vague." for dim in ("contradictions", "altitude")]


@pytest.mark.asyncio
async def test_llm_prompt_review_sees_subagents_and_output_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """The judge is shown frontmatter-declared delegation and schema, or it reports them as missing."""
    from types import SimpleNamespace

    from abt.doctor import llm_rules
    from abt.profiles.models import ProfileTarget
    from abt.project import ProjectConfig
    from abt.runtime_context import reset_runtime, set_runtime

    seen: list[str] = []

    class _Model:
        async def ainvoke(self, messages):
            seen.extend(str(m.content) for m in messages)
            return SimpleNamespace(content='{"verdict": "pass"}')

    monkeypatch.setattr(llm_rules, "create_model", lambda *a, **k: _Model())
    set_runtime(ProfileTarget(type="bedrock", model_id="m", credentials={}), ProjectConfig())
    resource = _ar(name="reviewer", activates=[ActivatesRef(name="analyst")]).model_copy(
        update={"output_schema": "review_result.ReviewResult"}
    )
    try:
        await llm_rules.llm_prompt_review(resource, project_config=None)
    finally:
        reset_runtime()
    prompt = "\n".join(seen)
    assert "analyst" in prompt
    assert "review_result.ReviewResult" in prompt


@pytest.mark.asyncio
async def test_collect_deep_findings_empty() -> None:
    out = await collect_deep_findings([], project_config=None)
    assert out == ()


@pytest.mark.asyncio
async def test_collect_deep_findings_preserves_agent_order(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.doctor import llm_rules

    async def fake_review(ar: AgentResource, *, project_config, max_prompt_chars: int = 14_000):
        return [
            DoctorFinding(
                agent=ar.name,
                rule="llm_prompt_review",
                severity="info",
                message=f"ok-{ar.name}",
                tip="",
                from_llm=True,
            )
        ]

    monkeypatch.setattr(llm_rules, "llm_prompt_review", fake_review)
    a = _ar(name="z_first", source_path="agents/z.md")
    b = _ar(name="a_second", source_path="agents/a.md")
    from abt.project import ProjectConfig

    pc = ProjectConfig.model_validate({"judge_model_id": "a-different-judge"})
    out = await collect_deep_findings([a, b], project_config=pc)
    assert [f.agent for f in out] == ["z_first", "a_second"]


@pytest.mark.asyncio
async def test_collect_deep_findings_respects_max_concurrency(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from abt.doctor import llm_rules
    from abt.project import ProjectConfig

    concurrent = 0
    peak = 0
    lock = asyncio.Lock()

    async def fake_review(ar: AgentResource, *, project_config, max_prompt_chars: int = 14_000):
        nonlocal concurrent, peak
        async with lock:
            concurrent += 1
            peak = max(peak, concurrent)
        await asyncio.sleep(0.05)
        async with lock:
            concurrent -= 1
        return []

    monkeypatch.setattr(llm_rules, "llm_prompt_review", fake_review)
    agents = [_ar(name=f"a{i}", source_path=f"agents/a{i}.md") for i in range(6)]
    pc = ProjectConfig.model_validate({"doctor_deep_max_concurrency": 2})
    await collect_deep_findings(agents, project_config=pc)
    assert peak <= 2


def test_resolve_doctor_agent_names_tag() -> None:
    a = _ar(name="a", tags=["infra"])
    b = _ar(name="b", tags=["app"], source_path="agents/b.md")
    m = _manifest({"a": a, "b": b})
    names = resolve_doctor_agent_names(m, filter_tag="infra")
    assert names == frozenset({"a"})


def test_doctor_engine_counts_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    (tmp_path / "agents").mkdir(parents=True)
    md = tmp_path / "agents" / "leaf.md"
    md.write_text(
        "---\n"
        "name: leaf\n"
        "description: Leaf agent for doctor unit test.\n"
        "tools:\n  - dummy_tool\n"
        "---\n\n"
        "You are brief.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  tools: tools\n",
        encoding="utf-8",
    )
    ar = _ar(
        name="leaf",
        description="Leaf agent for doctor unit test.",
        system_prompt="You are brief.",
        tools=["dummy_tool"],
        source_path="agents/leaf.md",
    )
    other = _ar(name="other", source_path="agents/o.md")
    m = _manifest({"leaf": ar, "other": other})
    eng = DoctorEngine(project_root=tmp_path)
    report = eng.run(m, agent_names=frozenset({"leaf"}))
    assert report.agents_checked == 1
    assert report.agent_names_checked == ("leaf",)
    rules_hit = {f.rule for f in report.findings}
    assert "missing_guardrails" in rules_hit


def test_doctor_engine_names_agent_and_variable_for_unset_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DOCTOR_TEST_UNSET_VAR", raising=False)
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "keyed.md").write_text(
        "---\n"
        "name: keyed\n"
        "description: Agent whose middleware reads an env_var.\n"
        "tools:\n  - t\n"
        "middleware:\n"
        "  - code_interpreter:\n"
        "      snapshot_signing_key: \"{{ env_var('DOCTOR_TEST_UNSET_VAR') }}\"\n"
        "---\n\nBody.\n",
        encoding="utf-8",
    )
    (tmp_path / "agents" / "plain.md").write_text(
        "---\nname: plain\ndescription: Agent without env_var middleware.\ntools:\n  - t\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  tools: tools\n", encoding="utf-8")
    keyed = _ar(name="keyed", tools=["t"], source_path="agents/keyed.md").model_copy(
        update={
            "middleware": [{"code_interpreter": {"snapshot_signing_key": "{{ env_var('DOCTOR_TEST_UNSET_VAR') }}"}}]
        }
    )
    plain = _ar(name="plain", tools=["t"], source_path="agents/plain.md")
    m = _manifest({"keyed": keyed, "plain": plain})

    report = DoctorEngine(project_root=tmp_path).run(m)

    env_findings = [f for f in report.findings if f.rule == "unset_env_var"]
    assert len(env_findings) == 1
    assert env_findings[0].agent == "keyed"
    assert env_findings[0].severity == "error"
    message = env_findings[0].message
    assert "\n" not in message
    assert "agent 'keyed'" in message
    assert "'DOCTOR_TEST_UNSET_VAR' is not set" in message
    assert "{{ env_var('DOCTOR_TEST_UNSET_VAR', '<default>') }}" in message
    # The failure in one agent must not stop the other agents from being checked.
    assert any(f.agent == "plain" and f.rule == "missing_guardrails" for f in report.findings)
    # The CLI exits 1 on an incomplete run, so an agent that could not be checked must mark it incomplete.
    assert report.unchecked_agents == ("keyed",)
    assert report.incomplete


def test_doctor_engine_lets_other_env_var_errors_propagate(tmp_path: Path) -> None:
    """Only a missing variable is reported as an unchecked agent; a bad type or default is still a crash."""
    from abt.context.namespace import EnvVarError
    from abt.doctor.registry import RuleRegistry

    def bad_bool(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
        raise EnvVarError("env_var('X', type='bool'): value 'maybe' is not a valid bool.")

    registry = RuleRegistry()
    registry.register("bad_bool", bad_bool)
    m = _manifest({"a": _ar(name="a", source_path="agents/a.md")})
    with pytest.raises(EnvVarError, match="not a valid bool"):
        DoctorEngine(project_root=tmp_path, registry=registry).run(m)


def test_doctor_engine_runs_plugin_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Third-party ``abt.doctor_rules`` entry points run once per project, not per agent."""
    from abt.doctor import engine as engine_mod

    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  tools: tools\n", encoding="utf-8")
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})

    class _FakePluginRule:
        name = "fake_plugin_rule"
        description = "always flags the project"

        def evaluate(self, *, project_root: Path, config: object) -> list[DoctorFinding]:
            assert project_root == tmp_path.resolve()
            return [DoctorFinding(agent="(project)", rule=self.name, severity="info", message="hit")]

    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {"fake_plugin_rule": _FakePluginRule()})

    eng = DoctorEngine(project_root=tmp_path)
    report = eng.run(m, agent_names=frozenset({"leaf"}))
    rules_hit = {f.rule for f in report.findings}
    assert "fake_plugin_rule" in rules_hit


class _SelectedPluginRule:
    """Opts into selection-aware checks; records what the engine handed it."""

    name = "selected_plugin_rule"
    description = "flags selected agents whose authored body mentions history"

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, str]] = []
        self.evaluate_calls = 0

    def evaluate(self, *, project_root: Path, config: object) -> list[DoctorFinding]:
        self.evaluate_calls += 1
        return []

    def evaluate_selected(
        self, *, project_root: Path, config: object, agents: Sequence[DoctorAgent]
    ) -> list[DoctorFinding]:
        self.seen = [(a.name, a.source_path.as_posix(), a.body) for a in agents]
        return [
            DoctorFinding(agent=a.name, rule=self.name, severity="warning", message="mentions history")
            for a in agents
            if "history" in a.body
        ]


def _selection_manifest() -> WritableManifest:
    invoice = _ar(name="invoice", source_path="agents/invoice.md", tags=["billing"])
    triage = _ar(name="triage", source_path="agents/triage.md", tags=["support"])
    return _manifest(
        {
            "invoice": invoice.model_copy(update={"raw_system_prompt": "Answer briefly."}),
            "triage": triage.model_copy(update={"raw_system_prompt": "Load all history."}),
        }
    )


def test_selection_aware_plugin_rule_only_sees_selected_agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``-s``/``--tag`` narrow what an ``evaluate_selected`` rule inspects, so unselected agents stay quiet."""
    from abt.doctor import engine as engine_mod

    rule = _SelectedPluginRule()
    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {rule.name: rule})
    m = _selection_manifest()
    eng = DoctorEngine(project_root=tmp_path)

    report = eng.run(m, agent_names=frozenset({"invoice"}))
    assert rule.seen == [("invoice", "agents/invoice.md", "Answer briefly.")]
    assert not [f for f in report.findings if f.rule == rule.name]

    report = eng.run(m, agent_names=frozenset({"triage"}))
    assert [f.agent for f in report.findings if f.rule == rule.name] == ["triage"]

    eng.run(m)
    assert [name for name, _, _ in rule.seen] == ["invoice", "triage"]
    # The selection-aware hook replaces evaluate rather than running alongside it, so findings never double up.
    assert rule.evaluate_calls == 0


def test_selection_hook_is_detected_by_method_not_by_other_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rule without ``description`` must not silently fall back to ``evaluate`` and go inert."""
    from abt.doctor import engine as engine_mod

    class _NoDescription:
        name = "no_description"

        def evaluate(self, *, project_root: Path, config: object) -> list[DoctorFinding]:
            return []

        def evaluate_selected(
            self, *, project_root: Path, config: object, agents: Sequence[DoctorAgent]
        ) -> list[DoctorFinding]:
            return [DoctorFinding(agent=a.name, rule=self.name, severity="info", message="hit") for a in agents]

    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {"no_description": _NoDescription()})

    report = DoctorEngine(project_root=tmp_path).run(_selection_manifest(), agent_names=frozenset({"invoice"}))
    assert [f.agent for f in report.findings if f.rule == "no_description"] == ["invoice"]


def test_failing_selection_hook_is_skipped_without_hiding_other_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.doctor import engine as engine_mod

    class _Broken:
        name = "broken_selected"
        description = "always raises"

        def evaluate(self, *, project_root: Path, config: object) -> list[DoctorFinding]:
            return []

        def evaluate_selected(
            self, *, project_root: Path, config: object, agents: Sequence[DoctorAgent]
        ) -> list[DoctorFinding]:
            raise RuntimeError("boom")

    good = _SelectedPluginRule()
    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {"broken_selected": _Broken(), good.name: good})

    report = DoctorEngine(project_root=tmp_path).run(_selection_manifest(), agent_names=frozenset({"triage"}))
    assert {f.rule for f in report.findings} >= {good.name}
    assert "broken_selected" not in {f.rule for f in report.findings}


def test_selection_aware_plugin_rule_skips_agents_that_were_not_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agents a selective compile left unrendered are not checked by built-in rules, so plugins never see them."""
    from abt.doctor import engine as engine_mod

    rule = _SelectedPluginRule()
    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {rule.name: rule})
    m = _selection_manifest()
    m.agents["triage"] = m.agents["triage"].model_copy(update={"compiled": False})

    DoctorEngine(project_root=tmp_path).run(m)
    assert [name for name, _, _ in rule.seen] == ["invoice"]


async def test_doctor_project_tag_filter_reaches_selection_aware_plugin_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``--tag`` filter and the plugin hook compose through ``doctor_project``."""
    from abt.commands.doctor import doctor_project
    from abt.doctor import engine as engine_mod

    rule = _SelectedPluginRule()
    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {rule.name: rule})

    report = await doctor_project(tmp_path, _selection_manifest(), filter_tag="billing")
    assert not [f for f in report.findings if f.rule == rule.name]
    assert [name for name, _, _ in rule.seen] == ["invoice"]


def test_doctor_engine_skips_broken_plugin_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plugin rule that raises is logged and skipped, not fatal to the whole run."""
    from abt.doctor import engine as engine_mod

    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  tools: tools\n", encoding="utf-8")
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})

    class _BrokenPluginRule:
        name = "broken_plugin_rule"
        description = "always raises"

        def evaluate(self, *, project_root: Path, config: object) -> list[DoctorFinding]:
            raise RuntimeError("boom")

    monkeypatch.setattr(engine_mod, "discover_plugin_rules", lambda: {"broken_plugin_rule": _BrokenPluginRule()})

    eng = DoctorEngine(project_root=tmp_path)
    report = eng.run(m, agent_names=frozenset({"leaf"}))
    assert "broken_plugin_rule" not in {f.rule for f in report.findings}


def test_missing_guardrails_clear_when_timeout_in_yaml(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent for doctor unit test.\ntools:\n  - t\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  tools: tools\n"
        "config:\n  middleware:\n    - run_timeout:\n        graceful_timeout_seconds: 300\n",
        encoding="utf-8",
    )
    ar = _ar(name="leaf", tools=["t"], source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})
    out = rule_missing_guardrails(ar, _ctx(project_root=tmp_path, manifest=m))
    assert out == []


def _compaction_project(tmp_path: Path, *, trigger: int) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent for doctor unit test.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  tools: tools\n"
        f"config:\n  middleware:\n    - compaction:\n        trigger: {trigger}\n",
        encoding="utf-8",
    )


def test_rule_compaction_trigger_exceeds_model_window_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    _compaction_project(tmp_path, trigger=170_000)
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})

    small_model = MagicMock()
    small_model.profile = {"max_input_tokens": 10_000}
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: object())
    monkeypatch.setattr("abt.llm_providers.create_model", lambda *a, **kw: small_model)

    out = rule_compaction_trigger_exceeds_model_window(ar, _ctx(project_root=tmp_path, manifest=m))
    assert len(out) == 1
    assert out[0].rule == "compaction_trigger_exceeds_model_window"
    assert "170,000" in out[0].message
    assert "9,000" in out[0].message


def test_rule_compaction_trigger_exceeds_model_window_ok_when_within_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock

    _compaction_project(tmp_path, trigger=170_000)
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})

    large_model = MagicMock()
    large_model.profile = {"max_input_tokens": 1_000_000}
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: object())
    monkeypatch.setattr("abt.llm_providers.create_model", lambda *a, **kw: large_model)

    out = rule_compaction_trigger_exceeds_model_window(ar, _ctx(project_root=tmp_path, manifest=m))
    assert out == []


def test_rule_compaction_trigger_exceeds_model_window_ok_without_compaction(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent for doctor unit test.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  tools: tools\n", encoding="utf-8")
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})
    out = rule_compaction_trigger_exceeds_model_window(ar, _ctx(project_root=tmp_path, manifest=m))
    assert out == []


def test_rule_compaction_trigger_exceeds_model_window_ok_when_model_unresolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _compaction_project(tmp_path, trigger=170_000)
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    m = _manifest({"leaf": ar})

    def _raise(*_a: object, **_kw: object) -> None:
        raise ValueError("no active profile")

    monkeypatch.setattr("abt.runtime_context.get_profile", _raise)

    out = rule_compaction_trigger_exceeds_model_window(ar, _ctx(project_root=tmp_path, manifest=m))
    assert out == []


def test_missing_guardrails_clear_when_token_budget_set(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent for doctor unit test.\ntools:\n  - t\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  tools: tools\n"
        "config:\n  middleware:\n    - token_budget:\n        max_total_tokens: 200000\n",
        encoding="utf-8",
    )
    ar = _ar(name="leaf", tools=["t"], source_path="agents/leaf.md")
    out = rule_missing_guardrails(ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar})))
    assert out == []


def _effort_agent(tmp_path: Path, *, effort: str | None) -> AgentResource:
    """An agent whose frontmatter sets ``model_kwargs.reasoning_effort`` (as compiled into the manifest)."""
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "leaf.md").write_text(
        "---\nname: leaf\ndescription: Leaf agent for doctor unit test.\n---\n\nBody.\n", encoding="utf-8"
    )
    (tmp_path / "abt.yaml").write_text("paths:\n  agents: agents\n  tools: tools\n", encoding="utf-8")
    ar = _ar(name="leaf", source_path="agents/leaf.md")
    return ar.model_copy(update={"model_kwargs": {"reasoning_effort": effort} if effort else None})


def _effort_rule_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, effort: str | None, levels: list[str] | None):
    from unittest.mock import MagicMock

    from abt.profiles.models import ProfileTarget

    ar = _effort_agent(tmp_path, effort=effort)
    m = _manifest({"leaf": ar})
    model = MagicMock()
    model.profile = {"reasoning_effort_levels": levels} if levels is not None else {}
    create_model = MagicMock(return_value=model)
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: ProfileTarget(model_id="anthropic:some-model"))
    monkeypatch.setattr("abt.llm_providers.create_model", create_model)
    out = rule_reasoning_effort_outside_model_profile(ar, _ctx(project_root=tmp_path, manifest=m))
    return out, create_model


def test_rule_reasoning_effort_outside_model_profile_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out, create_model = _effort_rule_run(tmp_path, monkeypatch, effort="minimal", levels=["low", "high"])
    assert len(out) == 1
    assert out[0].rule == "reasoning_effort_outside_model_profile"
    assert out[0].severity == "warning"
    assert "minimal" in out[0].message
    assert "low, high" in out[0].message
    # the model is built without the effort under test, so a provider that rejects it at construction
    # cannot hide the finding; the agent's other kwargs still apply
    built_with = create_model.call_args.kwargs["extra_model_kwargs"]
    assert built_with["reasoning_effort"] is None
    assert built_with["temperature"] == 0.2


def test_rule_reasoning_effort_outside_model_profile_ok_when_declared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, _ = _effort_rule_run(tmp_path, monkeypatch, effort="low", levels=["low", "high"])
    assert out == []


def test_rule_reasoning_effort_outside_model_profile_silent_when_profile_declares_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Profiles lag new models: an empty profile is "unknown", not "unsupported"."""
    out, _ = _effort_rule_run(tmp_path, monkeypatch, effort="max", levels=None)
    assert out == []


def test_rule_reasoning_effort_outside_model_profile_skips_agents_without_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, create_model = _effort_rule_run(tmp_path, monkeypatch, effort=None, levels=["low"])
    assert out == []
    create_model.assert_not_called()


def test_rule_reasoning_effort_outside_model_profile_ok_when_model_unresolvable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ar = _effort_agent(tmp_path, effort="low")
    m = _manifest({"leaf": ar})

    def _raise(*_a: object, **_kw: object) -> None:
        raise ValueError("no active profile")

    monkeypatch.setattr("abt.runtime_context.get_profile", _raise)
    assert rule_reasoning_effort_outside_model_profile(ar, _ctx(project_root=tmp_path, manifest=m)) == []


def _real_model_effort_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, target, model_id: str, effort=None):
    """Run the effort rule through the real ``create_model`` (no network: models are only constructed)."""
    ar = _effort_agent(tmp_path, effort=effort).model_copy(update={"model_id": model_id})
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: target)
    return rule_reasoning_effort_outside_model_profile(
        ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar}))
    )


def test_rule_reasoning_effort_outside_model_profile_ignores_target_kwargs_a_provider_alias_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``profiles.providers`` aliases build an ephemeral profile without the target's ``model_kwargs``,
    so a target-only effort is never sent to the aliased model and must not be flagged."""
    from abt.profiles.models import ProfileTarget, ProviderConfig

    target = ProfileTarget(
        model_id="anthropic:claude-sonnet-4-6",
        model_kwargs={"reasoning_effort": "xhigh"},
        providers={"alias": ProviderConfig(type="anthropic", api_key="not-a-real-key")},
    )
    out = _real_model_effort_run(tmp_path, monkeypatch, target=target, model_id="alias:claude-sonnet-4-6")
    assert out == []


def test_rule_reasoning_effort_outside_model_profile_flags_target_kwargs_on_the_target_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counterpart: with no alias the target's own ``model_kwargs`` do reach the model, so they are checked."""
    from abt.profiles.models import ProfileTarget

    target = ProfileTarget(
        model_id="anthropic:claude-sonnet-4-6",
        model_kwargs={"reasoning_effort": "xhigh"},
        credentials={"anthropic": {"api_key": "not-a-real-key"}},
    )
    out = _real_model_effort_run(tmp_path, monkeypatch, target=target, model_id="anthropic:claude-sonnet-4-6")
    assert [f.rule for f in out] == ["reasoning_effort_outside_model_profile"]


def test_rule_reasoning_effort_outside_model_profile_flags_a_level_the_provider_rejects_at_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some integrations raise on an unsupported level when the model is built (Bedrock does). The model
    must be built without it so the profile can still be read and the problem reported."""
    pytest.importorskip("langchain_aws")  # optional `bedrock` extra; without it the rule is a silent no-op
    from abt.profiles.models import ProfileTarget

    model_id = "bedrock_converse:eu.anthropic.claude-sonnet-4-6"
    out = _real_model_effort_run(
        tmp_path,
        monkeypatch,
        target=ProfileTarget(model_id=model_id, region="eu-central-1"),
        model_id=model_id,
        effort="xhigh",
    )
    assert [f.rule for f in out] == ["reasoning_effort_outside_model_profile"]
    assert "low, medium, high, max" in out[0].message


def test_rule_high_temperature_with_tools_tip_names_effort() -> None:
    r = _ar(name="a", tools=["t"], temperature=0.9)
    out = rule_high_temperature_with_tools(r, _ctx(manifest=_manifest({"a": r})))
    assert "reasoning_effort" in out[0].tip


def test_doctor_report_merge_findings() -> None:
    from abt.doctor.models import DoctorFinding

    r = DoctorReport(findings=(), agents_checked=0, agent_names_checked=())
    f = DoctorFinding(agent="a", rule="x", severity="info", message="m", tip="")
    r2 = r.with_extra_findings((f,))
    assert len(r2.findings) == 1


def test_ensure_static_rules_registered_does_not_skip_with_existing_custom_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from abt.doctor import static_rules

    reg = RuleRegistry()
    reg.register("custom_rule", lambda _a, _ctx: [])
    monkeypatch.setattr(static_rules, "default_registry", reg)

    static_rules.ensure_static_rules_registered()
    rule_ids = {r.rule_id for r in reg.rules()}

    assert "custom_rule" in rule_ids
    assert "missing_guardrails" in rule_ids
    assert "aggressive_prompt_language" in rule_ids


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"verdict": "fail", "evidence": "do X", "message": "Loop risk"}', "Loop risk (\u201cdo X\u201d)"),
        ('```json\n{"verdict": "fail", "evidence": "", "message": "Loop risk"}\n```', "Loop risk"),
        ('{"verdict": "pass", "evidence": "", "message": ""}', None),
        ('{"verdict": "unknown", "evidence": "", "message": "Cannot tell"}', None),
        ('{"verdict": "fail", "evidence": "", "message": ""}', None),
        ('[{"verdict": "fail", "evidence": "", "message": "Loop risk"}]', "Loop risk"),
        ('{"verdict": "fail", "message": "a"} {"verdict": "fail", "message": "b"}', None),
        ("not json", None),
        ("{broken", None),
    ],
)
def test_parse_verdict_reports_only_failures(raw: str, expected: str | None) -> None:
    assert _parse_verdict(raw) == expected


async def _review(monkeypatch: pytest.MonkeyPatch, resource: AgentResource, replies):
    """Run ``llm_prompt_review`` with a scripted judge; return (findings, system prompts the judge saw)."""
    from types import SimpleNamespace

    from abt.doctor import llm_rules
    from abt.profiles.models import ProfileTarget
    from abt.project import ProjectConfig
    from abt.runtime_context import reset_runtime, set_runtime

    system_prompts: list[str] = []
    script = iter(replies)

    class _Model:
        async def ainvoke(self, messages):
            system_prompts.append(str(messages[0].content))
            reply = next(script)
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(content=reply)

    monkeypatch.setattr(llm_rules, "create_model", lambda *a, **k: _Model())
    set_runtime(ProfileTarget(type="bedrock", model_id="m", credentials={}), ProjectConfig())
    try:
        findings = await llm_rules.llm_prompt_review(resource, project_config=None)
    finally:
        reset_runtime()
    return findings, system_prompts


_UNKNOWN = '{"verdict": "unknown", "evidence": "", "message": ""}'
_FAIL = '{"verdict": "fail", "evidence": "", "message": "Problem."}'


@pytest.mark.asyncio
async def test_llm_prompt_review_judges_each_dimension_in_its_own_call(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = _ar(name="a", tools=["t"])
    findings, system_prompts = await _review(monkeypatch, resource, [_UNKNOWN] * 4)
    assert findings == []
    dims = ("exit_conditions", "tool_routing", "contradictions", "altitude")
    assert len(system_prompts) == 4
    for dim, sp in zip(dims, system_prompts, strict=True):
        assert f"Aspect under review: {dim}" in sp


@pytest.mark.asyncio
async def test_llm_prompt_review_skips_loop_and_routing_checks_for_a_one_shot_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No tools and no subagents: it answers once, so it cannot loop and has nothing to route."""
    findings, system_prompts = await _review(monkeypatch, _ar(name="a"), [_UNKNOWN] * 2)
    assert findings == []
    assert len(system_prompts) == 2
    assert not any(dim in sp for sp in system_prompts for dim in ("exit_conditions", "tool_routing"))


@pytest.mark.asyncio
async def test_llm_prompt_review_judges_tool_routing_for_subagent_only_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = _ar(name="a", activates=[ActivatesRef(name="b")])
    _, system_prompts = await _review(monkeypatch, resource, [_UNKNOWN] * 4)
    assert any("exit_conditions" in sp for sp in system_prompts)
    assert any("tool_routing" in sp for sp in system_prompts)


@pytest.mark.asyncio
async def test_llm_prompt_review_keeps_earlier_verdicts_when_a_later_call_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    findings, system_prompts = await _review(monkeypatch, _ar(name="a"), [_FAIL, RuntimeError("throttled")])
    assert [f.message for f in findings] == [
        "[contradictions] Problem.",
        "LLM prompt review failed (model invocation error).",
    ]
    assert len(system_prompts) == 2


@pytest.mark.asyncio
async def test_llm_prompt_review_only_reports_fail_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    pass_ = '{"verdict": "pass", "evidence": "", "message": ""}'
    findings, _ = await _review(monkeypatch, _ar(name="a", tools=["t"]), [pass_, _FAIL, "not json", _UNKNOWN])
    assert [f.message for f in findings] == ["[tool_routing] Problem."]


def test_parse_verdict_truncates_long_evidence() -> None:
    raw = '{"verdict": "fail", "evidence": "' + "x" * 500 + '", "message": "Loop risk"}'
    out = _parse_verdict(raw)
    assert out is not None
    assert len(out) < 220
    assert out.endswith("\u2026\u201d)")


@pytest.mark.asyncio
async def test_doctor_project_deep_reviews_only_runnable_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selective compile leaves other agents unrendered; reviewing their empty prompts only produces noise."""
    from abt.commands import doctor as doctor_cmd

    reviewed: list[str] = []

    async def fake_collect(agents: list[AgentResource], *, project_config):
        reviewed.extend(a.name for a in agents)
        return ()

    monkeypatch.setattr(doctor_cmd, "collect_deep_findings", fake_collect)
    compiled = _ar(name="compiled", source_path="agents/compiled.md")
    skipped = _ar(name="skipped", system_prompt="", source_path="agents/skipped.md").model_copy(
        update={"compiled": False}
    )
    manifest = _manifest({"compiled": compiled, "skipped": skipped})

    await doctor_cmd.doctor_project(tmp_path, manifest, deep=True)
    assert reviewed == ["compiled"]


async def _same_model(monkeypatch: pytest.MonkeyPatch, agents: list[AgentResource], judge: str | None, default: str):
    from abt.doctor import llm_rules
    from abt.profiles.models import ProfileTarget
    from abt.project import ProjectConfig

    async def no_findings(ar: AgentResource, *, project_config, max_prompt_chars: int = 14_000):
        return []

    monkeypatch.setattr(llm_rules, "llm_prompt_review", no_findings)
    monkeypatch.setattr(llm_rules, "get_profile", lambda: ProfileTarget(model_id=default))
    pc = ProjectConfig.model_validate({"judge_model_id": judge} if judge else {})
    return await collect_deep_findings(agents, project_config=pc)


@pytest.mark.asyncio
async def test_no_same_model_finding_for_a_default_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no judge_model_id every fresh project judges with the agents' own model; nobody could have avoided it."""
    assert await _same_model(monkeypatch, [_ar(name="a")], judge=None, default="m") == ()


@pytest.mark.asyncio
async def test_same_model_finding_when_judge_is_pinned_to_the_profile_default_agents_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _same_model(monkeypatch, [_ar(name="a")], judge="m", default="m")
    assert [(f.agent, f.rule, f.severity) for f in out] == [("(project)", "llm_judge_same_model", "info")]


@pytest.mark.asyncio
async def test_same_model_finding_counts_only_agents_on_the_judges_model(monkeypatch: pytest.MonkeyPatch) -> None:
    same = _ar(name="same", source_path="agents/same.md").model_copy(update={"model_id": "judge-m"})
    other = _ar(name="other", source_path="agents/other.md").model_copy(update={"model_id": "agent-m"})
    out = await _same_model(monkeypatch, [same, other], judge="judge-m", default="agent-m")
    assert [f.rule for f in out] == ["llm_judge_same_model"]
    assert "1 agent(s)" in out[0].message
    assert await _same_model(monkeypatch, [other], judge="judge-m", default="agent-m") == ()


@pytest.mark.asyncio
async def test_no_same_model_finding_when_the_judge_differs_from_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _same_model(monkeypatch, [_ar(name="a")], judge="judge-m", default="agent-m") == ()


def test_rule_empty_description_boundary_and_whitespace() -> None:
    caller = _ar(name="caller", activates=[ActivatesRef(name="a")], source_path="agents/caller.md")

    def run(desc: str) -> list[DoctorFinding]:
        target = _ar(name="a", description=desc)
        return rule_empty_description(target, _ctx(manifest=_manifest({"caller": caller, "a": target})))

    assert run("123456789") != []  # 9 chars
    assert run("1234567890") == []  # 10 chars
    assert run("          ") != []  # whitespace only is empty
    assert run("") != []


def test_rule_context_bloat_boundary_is_a_quarter_of_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.doctor import rules

    _model_window(monkeypatch, max_input_tokens=1_000)
    monkeypatch.setattr(rules, "estimate_tokens", lambda text: 250)
    r = _ar(name="a")
    assert [f.rule for f in rule_context_bloat(r, _ctx(manifest=_manifest({"a": r})))] == ["context_bloat"]
    monkeypatch.setattr(rules, "estimate_tokens", lambda text: 249)
    assert rule_context_bloat(r, _ctx(manifest=_manifest({"a": r}))) == []


def test_rule_context_bloat_measures_the_runtime_prompt_not_the_inlined_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large context is a file pointer at runtime; the manifest snapshot inlines it and would over-report."""
    _model_window(monkeypatch, max_input_tokens=1_000)
    r = _ar(name="a", system_prompt="alpha beta gamma delta " * 500).model_copy(
        update={"runtime_system_prompt": "Read /workspace/context/big.md when needed."}
    )
    assert rule_context_bloat(r, _ctx(manifest=_manifest({"a": r}))) == []


def test_rule_context_bloat_counts_few_shots(monkeypatch: pytest.MonkeyPatch) -> None:
    _model_window(monkeypatch, max_input_tokens=1_000)
    r = _ar(name="a", system_prompt="short", few_shots=["alpha beta gamma delta " * 100])
    assert [f.rule for f in rule_context_bloat(r, _ctx(manifest=_manifest({"a": r})))] == ["context_bloat"]


@pytest.mark.parametrize(
    "prompt",
    [
        "MUSTARD and ALWAYSON and NEVERLAND are words, not directives.",
        "You must, always, never do this; important and critical in lowercase are fine.",
        "You MUST do this. NEVER do that.",
    ],
)
def test_rule_aggressive_prompt_language_ignores_lookalikes_and_two_directives(prompt: str) -> None:
    r = _on_claude(_ar(name="a", system_prompt=prompt))
    assert rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r}))) == []


def test_rule_aggressive_prompt_language_reads_the_authored_body_not_rendered_context() -> None:
    """Shouting inside an inlined context document is not the author's prompt style."""
    r = _on_claude(_ar(name="a", system_prompt="Policy: MUST NEVER ALWAYS IMPORTANT")).model_copy(
        update={"raw_system_prompt": "Follow the policy below.\n{{ context.policy() }}"}
    )
    assert rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r}))) == []


@pytest.mark.parametrize(
    ("model_id", "flagged"),
    [
        ("eu.anthropic.claude-haiku-4-5-20251001-v1:0", False),
        ("claude-sonnet-4-20250514", False),
        ("claude-opus-4-5", False),
        ("claude-opus-4-6", True),
        ("anthropic:claude-opus-4-7", True),
        ("claude-sonnet-5-5", True),
        ("claude-haiku-5-5", True),
        ("gpt-5", False),
    ],
)
def test_rule_thinking_budget_tokens_deprecated_depends_on_the_claude_version(
    tmp_path: Path, model_id: str, flagged: bool
) -> None:
    ar = _thinking_agent(tmp_path, thinking={"type": "enabled", "budget_tokens": 2000}).model_copy(
        update={"model_id": model_id}
    )
    out = rule_thinking_budget_tokens_deprecated(ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar})))
    assert bool(out) is flagged
    if flagged:
        assert model_id in out[0].message


def test_rule_thinking_budget_tokens_deprecated_uses_the_profile_model_when_agent_sets_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.profiles.models import ProfileTarget

    ar = _thinking_agent(tmp_path, thinking={"type": "enabled", "budget_tokens": 2000})
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: ProfileTarget(model_id="claude-opus-4-7"))
    out = rule_thinking_budget_tokens_deprecated(ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar})))
    assert [f.rule for f in out] == ["thinking_budget_tokens_deprecated"]


def test_rule_thinking_budget_tokens_deprecated_silent_when_model_unknown(tmp_path: Path) -> None:
    ar = _thinking_agent(tmp_path, thinking={"type": "enabled", "budget_tokens": 2000})
    assert (
        rule_thinking_budget_tokens_deprecated(ar, _ctx(project_root=tmp_path, manifest=_manifest({"leaf": ar}))) == []
    )


_SHOUTING = "You MUST delegate. NEVER answer directly. ALWAYS be brief."


@pytest.mark.parametrize(
    ("model_id", "flagged"),
    [
        ("claude-opus-4-4", False),
        ("claude-sonnet-4-20250514", False),
        ("claude-opus-4-5", True),
        ("eu.anthropic.claude-haiku-4-5-20251001-v1:0", True),
        ("claude-sonnet-5-5", True),
        ("gpt-5", False),
        (None, False),
    ],
)
def test_rule_aggressive_prompt_language_only_flags_models_that_follow_the_prompt_closely(
    model_id: str | None, flagged: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On older models emphasis is how you got tools used, so telling people to drop it would be wrong."""
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: (_ for _ in ()).throw(RuntimeError("no profile")))
    r = _ar(name="a", system_prompt=_SHOUTING).model_copy(update={"model_id": model_id})
    assert bool(rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r})))) is flagged


def test_rule_aggressive_prompt_language_uses_the_profile_model_when_agent_sets_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from abt.profiles.models import ProfileTarget

    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: ProfileTarget(model_id="claude-opus-4-7"))
    r = _ar(name="a", system_prompt=_SHOUTING)
    assert [f.rule for f in rule_aggressive_prompt_language(r, _ctx(manifest=_manifest({"a": r})))] == [
        "aggressive_prompt_language"
    ]


def _retry(prompt: str, *, tools: list[str] | None = None, activates: list[ActivatesRef] | None = None):
    r = _ar(
        name="a", system_prompt=prompt, tools=["t"] if tools is None and not activates else tools, activates=activates
    )
    return rule_unbounded_retry_language(r, _ctx(manifest=_manifest({"a": r})))


@pytest.mark.parametrize(
    "prompt",
    [
        "Call the API. Keep trying until it works.",
        "Never give up on the task.",
        "Retry until the request succeeds",
        "Do not stop until every ticket is closed.\nThen summarize.",
    ],
)
def test_rule_unbounded_retry_language_flags_open_ended_retry(prompt: str) -> None:
    out = _retry(prompt)
    assert [(f.rule, f.severity) for f in out] == [("unbounded_retry_language", "info")]


@pytest.mark.parametrize(
    "prompt",
    [
        "Keep trying, at most 3 attempts, then report the failure.",
        "Retry until it succeeds or the 30 second timeout is reached.",
        "Keep retrying up to 5 times.",
        "Continue until you have a final answer, but never more than 4 tries.",
        "Call the tool once and report the result.",
    ],
)
def test_rule_unbounded_retry_language_allows_a_stated_bound(prompt: str) -> None:
    assert _retry(prompt) == []


def test_rule_unbounded_retry_language_judges_each_sentence_on_its_own() -> None:
    """A bound in one sentence does not excuse an unbounded instruction in another."""
    assert _retry("Retry at most 3 times. Never give up on the user.") != []


def test_rule_unbounded_retry_language_ignores_agents_that_cannot_loop() -> None:
    assert _retry("Keep trying until it works.", tools=[]) == []
    assert _retry("Keep trying until it works.", tools=[], activates=[ActivatesRef(name="b")]) != []


def _siblings(**descriptions: str) -> tuple[AgentResource, DoctorRuleContext]:
    parent = _ar(name="parent", activates=[ActivatesRef(name=n) for n in descriptions], source_path="agents/p.md")
    agents = {"parent": parent} | {
        n: _ar(name=n, description=d, source_path=f"agents/{n}.md") for n, d in descriptions.items()
    }
    return parent, _ctx(manifest=_manifest(agents))


def test_rule_confusable_subagents_warns_on_near_identical_descriptions() -> None:
    parent, ctx = _siblings(
        refunds="Handles customer refund requests and issues refunds quickly and politely",
        returns="Handles customer refund requests and issues returns quickly and politely",
    )  # 9 shared words of 11 = 82% overlap
    out = rule_confusable_subagents(parent, ctx)
    assert [(f.agent, f.rule, f.severity) for f in out] == [("parent", "confusable_subagents", "warning")]
    assert "'refunds' and 'returns'" in out[0].message


def test_rule_confusable_subagents_allows_distinct_descriptions() -> None:
    parent, ctx = _siblings(
        refunds="Handles customer refund requests and issues refunds",
        shipping="Tracks parcels and reports carrier delivery estimates",
    )
    assert rule_confusable_subagents(parent, ctx) == []


def test_rule_confusable_subagents_skips_descriptions_too_short_to_compare() -> None:
    parent, ctx = _siblings(a="Does things", b="Does things")
    assert rule_confusable_subagents(parent, ctx) == []


def test_rule_confusable_subagents_needs_two_subagents_and_ignores_unknown_ones() -> None:
    lone = _ar(name="parent", activates=[ActivatesRef(name="a"), ActivatesRef(name="ghost")], source_path="agents/p.md")
    only = _ar(name="a", description="Handles customer refund requests and issues refunds", source_path="agents/a.md")
    assert rule_confusable_subagents(lone, _ctx(manifest=_manifest({"parent": lone, "a": only}))) == []


def test_rule_confusable_subagents_lists_every_confusable_pair() -> None:
    same = "Handles customer refund requests and issues refunds"
    parent, ctx = _siblings(a=same, b=same, c=same)
    assert len(rule_confusable_subagents(parent, ctx)) == 3


def test_rule_confusable_subagents_threshold_is_high_enough_to_ignore_a_one_word_difference_in_a_short_text() -> None:
    parent, ctx = _siblings(
        refunds="Handles customer refund requests and issues refunds",
        returns="Handles customer refund requests and issues returns",
    )  # 6 shared words of 8 = 75% overlap
    assert rule_confusable_subagents(parent, ctx) == []


async def test_doctor_disable_drops_only_that_rule_on_that_agent(tmp_path: Path) -> None:
    from abt.commands.doctor import doctor_project
    from abt.runtime.agent_spec import DoctorConfig

    quiet = _ar(name="quiet", tools=["slack_post"], system_prompt="Rewrite the text.").model_copy(
        update={"doctor": DoctorConfig(disable=["tool_prompt_mismatch"])}
    )
    other = _ar(name="other", tools=["slack_post"], system_prompt="Rewrite the text.")
    report = await doctor_project(tmp_path, _manifest({"quiet": quiet, "other": other}))

    found = {(f.agent, f.rule) for f in report.findings}
    assert ("quiet", "tool_prompt_mismatch") not in found
    assert ("quiet", "missing_guardrails") in found
    assert ("other", "tool_prompt_mismatch") in found


def test_agent_frontmatter_doctor_block_rejects_unknown_keys() -> None:
    from pydantic import ValidationError

    from abt.runtime.agent_spec import AgentSpecCore

    spec = AgentSpecCore.model_validate({"name": "a", "description": "d", "doctor": {"disable": ["context_bloat"]}})
    assert spec.doctor is not None
    assert spec.doctor.disable == ["context_bloat"]
    with pytest.raises(ValidationError):
        AgentSpecCore.model_validate({"name": "a", "description": "d", "doctor": {"disabel": ["context_bloat"]}})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("context_bloat", ["context_bloat"]), ([" a ", "a", "", "b"], ["a", "b"]), (None, [])],
)
def test_doctor_disable_normalizes_ids(raw: object, expected: list[str]) -> None:
    from abt.runtime.agent_spec import DoctorConfig

    assert DoctorConfig.model_validate({"disable": raw}).disable == expected


@pytest.mark.parametrize("raw", [[1, "a"], [["a", "b"]], {"a": 1}])
def test_doctor_disable_rejects_items_that_would_mute_nothing(raw: object) -> None:
    from pydantic import ValidationError

    from abt.runtime.agent_spec import DoctorConfig

    with pytest.raises(ValidationError):
        DoctorConfig.model_validate({"disable": raw})


async def test_doctor_disable_also_filters_deep_findings_and_counts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.commands import doctor as doctor_cmd
    from abt.runtime.agent_spec import DoctorConfig

    async def _fake_deep(agents: list[AgentResource], *, project_config: object) -> tuple[DoctorFinding, ...]:
        return tuple(
            DoctorFinding(agent=a.name, rule="llm_prompt_review", severity="warning", message="m", from_llm=True)
            for a in agents
        )

    monkeypatch.setattr(doctor_cmd, "collect_deep_findings", _fake_deep)
    quiet = _ar(name="quiet").model_copy(update={"doctor": DoctorConfig(disable=["llm_prompt_review"])})
    report = await doctor_cmd.doctor_project(tmp_path, _manifest({"quiet": quiet, "loud": _ar(name="loud")}), deep=True)

    assert [(f.agent, f.rule) for f in report.findings] == [("loud", "llm_prompt_review")]
    assert report.suppressed == 1


_SLACK_POST_TOOL = """\
from langchain_core.tools import tool

@tool
def slack_post(text: str) -> str:
    \"\"\"Post text to Slack.\"\"\"
    return text
"""


def _write_slack_post_tool(root: Path) -> None:
    (root / "tools").mkdir()
    (root / "tools" / "slack_post.py").write_text(_SLACK_POST_TOOL, encoding="utf-8")


async def test_doctor_disable_from_a_real_agent_file_reaches_doctor(tmp_path: Path) -> None:
    from abt.artifacts.compile import compile_manifest
    from abt.commands.doctor import doctor_project

    (tmp_path / "agents").mkdir()
    _write_slack_post_tool(tmp_path)
    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    body = "---\nname: {n}\ndescription: A sufficiently long description.\ntools: [slack_post]\n{extra}---\n\nRewrite."
    (tmp_path / "agents" / "quiet.md").write_text(
        body.format(n="quiet", extra="doctor:\n  disable: tool_prompt_mismatch\n"), encoding="utf-8"
    )
    (tmp_path / "agents" / "loud.md").write_text(body.format(n="loud", extra=""), encoding="utf-8")

    report = await doctor_project(tmp_path, compile_manifest(tmp_path))

    found = {(f.agent, f.rule) for f in report.findings}
    assert ("quiet", "tool_prompt_mismatch") not in found
    assert ("loud", "tool_prompt_mismatch") in found
    assert report.suppressed == 1


def _with_project_disable(manifest: WritableManifest, ids: list[str]) -> WritableManifest:
    from abt.artifacts.models import CompiledProjectConfig

    return manifest.model_copy(update={"project_config": CompiledProjectConfig(doctor_disable=ids)})


def test_config_doctor_disable_parses_and_rejects_unknown_keys(tmp_path: Path) -> None:
    from abt.exceptions import ProjectConfigError
    from abt.project import ProjectConfig

    (tmp_path / "abt.yaml").write_text("config:\n  doctor:\n    disable: [ a , a, b ]\n", encoding="utf-8")
    assert ProjectConfig.from_abt_yaml(tmp_path).doctor_disable == ["a", "b"]

    (tmp_path / "abt.yaml").write_text("config:\n  doctor:\n    disable: context_bloat\n", encoding="utf-8")
    assert ProjectConfig.from_abt_yaml(tmp_path).doctor_disable == ["context_bloat"]

    (tmp_path / "abt.yaml").write_text("config:\n  doctor:\n    disabel: [a]\n", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="disabel"):
        ProjectConfig.from_abt_yaml(tmp_path)


async def test_project_disable_drops_the_rule_for_every_agent_and_project_findings(tmp_path: Path) -> None:
    from abt.commands.doctor import doctor_project

    (tmp_path / "abt_packages.yml").write_text("packages: [\n", encoding="utf-8")
    agents = {n: _ar(name=n, tools=["slack_post"], system_prompt="Rewrite.") for n in ("a", "b")}
    manifest = _with_project_disable(_manifest(agents), ["tool_prompt_mismatch", "abt_packages_yml"])
    report = await doctor_project(tmp_path, manifest)
    unmuted = await doctor_project(tmp_path, _with_project_disable(manifest, []))

    found = {(f.agent, f.rule) for f in report.findings}
    assert not {r for _, r in found} & {"tool_prompt_mismatch", "abt_packages_yml"}
    assert ("a", "missing_guardrails") in found
    assert report.suppressed == len(unmuted.findings) - len(report.findings) > 0


async def test_unknown_disable_ids_are_reported_in_both_layers_and_cannot_be_muted(tmp_path: Path) -> None:
    from abt.commands.doctor import doctor_project
    from abt.runtime.agent_spec import DoctorConfig

    a = _ar(name="a").model_copy(update={"doctor": DoctorConfig(disable=["typo_agent", "unknown_disabled_rule"])})
    manifest = _with_project_disable(_manifest({"a": a}), ["typo_project"])
    report = await doctor_project(tmp_path, manifest)

    unknown = {f.agent: f.message for f in report.findings if f.rule == "unknown_disabled_rule"}
    assert "typo_project" in unknown["(project)"]
    assert "typo_agent" in unknown["a"]
    assert "unknown_disabled_rule" in unknown["a"]


async def test_unset_env_var_rule_id_can_be_disabled_without_an_unknown_rule_warning(tmp_path: Path) -> None:
    from abt.commands.doctor import doctor_project
    from abt.doctor.models import UNSET_ENV_VAR_RULE
    from abt.runtime.agent_spec import DoctorConfig

    a = _ar(name="a").model_copy(update={"doctor": DoctorConfig(disable=[UNSET_ENV_VAR_RULE])})
    report = await doctor_project(tmp_path, _manifest({"a": a}))

    assert "unknown_disabled_rule" not in {f.rule for f in report.findings}


async def test_disable_from_abt_yaml_reaches_doctor_through_compile(tmp_path: Path) -> None:
    from abt.artifacts.compile import compile_manifest
    from abt.commands.doctor import doctor_project

    (tmp_path / "agents").mkdir()
    _write_slack_post_tool(tmp_path)
    (tmp_path / "abt.yaml").write_text("config:\n  doctor:\n    disable: [tool_prompt_mismatch]\n", encoding="utf-8")
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: A sufficiently long description.\ntools: [slack_post]\n---\n\nRewrite.",
        encoding="utf-8",
    )
    report = await doctor_project(tmp_path, compile_manifest(tmp_path))

    assert "tool_prompt_mismatch" not in {f.rule for f in report.findings}
    assert report.suppressed == 1


async def test_unknown_ids_are_only_reported_for_checked_agents(tmp_path: Path) -> None:
    from abt.commands.doctor import doctor_project
    from abt.runtime.agent_spec import DoctorConfig

    def typo(name: str, tag: str) -> AgentResource:
        return _ar(name=name, tags=[tag]).model_copy(update={"doctor": DoctorConfig(disable=["typo"])})

    manifest = _with_project_disable(_manifest({"in": typo("in", "x"), "out": typo("out", "y")}), ["project_typo"])
    report = await doctor_project(tmp_path, manifest, filter_tag="x")

    assert {f.agent for f in report.findings if f.rule == "unknown_disabled_rule"} == {"(project)", "in"}


async def test_deep_and_project_rule_ids_are_known(tmp_path: Path) -> None:
    from abt.commands.doctor import doctor_project

    manifest = _with_project_disable(
        _manifest({"a": _ar(name="a")}), ["llm_prompt_review", "llm_judge_same_model", "abt_packages_yml"]
    )
    report = await doctor_project(tmp_path, manifest)

    assert "unknown_disabled_rule" not in {f.rule for f in report.findings}


async def test_installed_plugin_rule_ids_are_known(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.commands.doctor import doctor_project
    from abt.doctor import suppression

    class _PluginRule:
        name = "my_plugin_rule"
        description = "never fires"

        def evaluate(self, *, project_root: object, config: object) -> list[object]:
            return []

    # The id is ``rule.name``; the entry-point key only locates the object.
    monkeypatch.setattr(suppression, "discover_plugin_rules", lambda: {"entry_point_key": _PluginRule()})
    manifest = _with_project_disable(_manifest({"a": _ar(name="a")}), ["my_plugin_rule", "entry_point_key"])
    report = await doctor_project(tmp_path, manifest)

    unknown = [f.message for f in report.findings if f.rule == "unknown_disabled_rule"]
    assert len(unknown) == 1 and "entry_point_key" in unknown[0] and "my_plugin_rule" not in unknown[0]


def test_a_manifest_written_before_doctor_disable_still_loads() -> None:
    from abt.artifacts.models import CompiledProjectConfig

    assert CompiledProjectConfig.model_validate({}).doctor_disable == []


async def test_a_quiet_plugin_rule_is_known_by_its_name_not_its_entry_point_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.commands.doctor import doctor_project
    from abt.doctor import suppression

    class _QuietRule:
        name = "my_plugin_rule"
        description = "never fires"

        def evaluate(self, *, project_root: Path, config: object) -> list[DoctorFinding]:
            return []

    monkeypatch.setattr(suppression, "discover_plugin_rules", lambda: {"entry_point_key": _QuietRule()})
    manifest = _with_project_disable(_manifest({"a": _ar(name="a")}), ["my_plugin_rule", "entry_point_key"])
    report = await doctor_project(tmp_path, manifest)

    unknown = [f.message for f in report.findings if f.rule == "unknown_disabled_rule"]
    assert len(unknown) == 1
    assert "entry_point_key" in unknown[0] and "my_plugin_rule" not in unknown[0]


def _use_profile(monkeypatch: pytest.MonkeyPatch, model_id: str) -> None:
    from abt.profiles import ProfileTarget

    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: ProfileTarget(model_id=model_id))


def test_rule_missing_provider_extra_errors_with_the_install_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.doctor.rules import rule_missing_provider_extra

    _use_profile(monkeypatch, "openai:gpt-4.1-mini")
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda package: False)
    r = _ar(name="a")
    out = rule_missing_provider_extra(r, _ctx(manifest=_manifest({"a": r})))
    assert [(f.rule, f.severity) for f in out] == [("missing_provider_extra", "error")]
    assert "'openai' extra" in out[0].message
    assert "abt-core[openai]" in out[0].tip


def test_rule_missing_provider_extra_silent_when_installed_or_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.doctor.rules import rule_missing_provider_extra

    r = _ar(name="a")
    ctx = _ctx(manifest=_manifest({"a": r}))
    _use_profile(monkeypatch, "openai:gpt-4.1-mini")
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda package: True)
    assert rule_missing_provider_extra(r, ctx) == []

    def _no_profile() -> None:
        raise RuntimeError("no profile")

    monkeypatch.setattr("abt.runtime_context.get_profile", _no_profile)
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda package: False)
    assert rule_missing_provider_extra(r, ctx) == []


def test_rule_missing_provider_extra_ignores_providers_without_an_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.doctor.rules import rule_missing_provider_extra

    _use_profile(monkeypatch, "groq:llama")
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda package: False)
    r = _ar(name="a")
    assert rule_missing_provider_extra(r, _ctx(manifest=_manifest({"a": r}))) == []


def _typed_manifest(tmp_path: Path, *, source_type: str, exposure_type: str, retriever_type: str) -> WritableManifest:
    from abt.exposures import ExposureResource
    from abt.retrievers.discovery import RetrieverResource
    from abt.sources import SourceResource

    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    return _manifest({}).model_copy(
        update={
            "sources": {
                "s": SourceResource(
                    unique_id="source.t.s",
                    name="s",
                    type=source_type,
                    credentials_ns="slack",
                    source_path="sources/s.yaml",
                )
            },
            "exposures": {
                "e": ExposureResource(
                    unique_id="exposure.t.e",
                    name="e",
                    type=exposure_type,
                    credentials_ns="slack",
                    source_path="exposures/e.yaml",
                )
            },
            "retrievers": {
                "r": RetrieverResource(
                    unique_id="retriever.t.r",
                    name="r",
                    type=retriever_type,
                    credentials_ns="jira",
                    source_path="retrievers/r.yaml",
                )
            },
        }
    )


def test_unknown_type_findings_suggest_the_closest_registered_type(tmp_path: Path) -> None:
    from abt.doctor.resource_types import unknown_type_findings

    manifest = _typed_manifest(tmp_path, source_type="slack_threadd", exposure_type="slak", retriever_type="jira_serch")
    out = unknown_type_findings(manifest, tmp_path)
    assert [f.rule for f in out] == ["unknown_resource_type"] * 3
    assert {f.severity for f in out} == {"error"}
    by_kind = {f.message.split(" ", 1)[0]: f.message for f in out}
    assert "sources/s.yaml" in by_kind["source"]
    assert "Did you mean 'slack_thread'?" in by_kind["source"]
    assert "Did you mean 'slack'?" in by_kind["exposure"]
    assert "Did you mean 'jira_search'?" in by_kind["retriever"]
    assert "Available retriever types:" in by_kind["retriever"]


def test_unknown_type_findings_silent_for_registered_types(tmp_path: Path) -> None:
    from abt.doctor.resource_types import unknown_type_findings

    manifest = _typed_manifest(
        tmp_path, source_type="slack_thread", exposure_type="slack", retriever_type="jira_search"
    )
    assert unknown_type_findings(manifest, tmp_path) == ()


def test_each_unknown_resource_has_its_own_baseline_key(tmp_path: Path) -> None:
    from abt.doctor.models import DoctorReport
    from abt.doctor.resource_types import unknown_type_findings

    manifest = _typed_manifest(tmp_path, source_type="slack_threadd", exposure_type="slak", retriever_type="jira_serch")
    findings = unknown_type_findings(manifest, tmp_path)
    keys = {f.baseline_key for f in findings}
    assert len(keys) == 3
    assert {f.agent for f in findings} == {"(project)"}
    one_baselined = frozenset({findings[0].baseline_key})
    report = DoctorReport(findings=findings, agents_checked=1)
    assert report.count_at_or_above("error", baselined=one_baselined) == 2


def test_a_provider_that_fails_to_import_is_reported_not_fatal(tmp_path: Path) -> None:
    from unittest.mock import patch

    from abt.doctor.resource_types import unknown_type_findings

    manifest = _typed_manifest(tmp_path, source_type="slack_thread", exposure_type="slak", retriever_type="jira_search")
    with patch("abt.sources.registry.list_source_provider_types", side_effect=ImportError("No module named 'boto3'")):
        out = unknown_type_findings(manifest, tmp_path)
    by_severity = {f.severity: f for f in out}
    assert "boto3" in by_severity["warning"].message
    assert "source types were not checked" in by_severity["warning"].message
    assert "Did you mean 'slack'?" in by_severity["error"].message
    assert len(out) == 2


def test_an_unknown_type_is_a_warning_for_a_resource_that_tolerates_missing_providers(tmp_path: Path) -> None:
    from abt.doctor.resource_types import unknown_type_findings
    from abt.io_models import IoFreshness

    manifest = _typed_manifest(tmp_path, source_type="slack_threadd", exposure_type="slak", retriever_type="jira_serch")
    tolerant = IoFreshness(on_missing_credentials="skip")
    manifest.sources["s"] = manifest.sources["s"].model_copy(update={"freshness": tolerant})
    severity = {f.message.split(" ", 1)[0]: f.severity for f in unknown_type_findings(manifest, tmp_path)}
    assert severity == {"source": "warning", "exposure": "error", "retriever": "error"}


def test_unknown_resource_type_can_be_disabled_project_wide() -> None:
    from abt.doctor.suppression import _known_rule_ids

    assert "unknown_resource_type" in _known_rule_ids()
