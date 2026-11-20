"""Tests for the declarative middleware registry, resolver, and factory path."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from abt.middleware.registry import (
    all_middleware_names,
    get_middleware_factory,
    order_middleware,
)
from abt.middleware.resolver import parse_middleware_list


class TestParseMiddlewareList:
    def test_none_returns_none(self):
        assert parse_middleware_list(None) is None

    def test_empty_list_returns_empty(self):
        assert parse_middleware_list([]) == []

    def test_single_key_dict(self):
        result = parse_middleware_list([{"loop_detection": {"enabled": True}}])
        assert result == [{"loop_detection": {"enabled": True}}]

    def test_bare_string_becomes_empty_config(self):
        result = parse_middleware_list(["tool_retry"])
        assert result == [{"tool_retry": {}}]

    def test_null_config_becomes_empty_dict(self):
        result = parse_middleware_list([{"collapse": None}])
        assert result == [{"collapse": {}}]

    def test_multiple_entries(self):
        result = parse_middleware_list(
            [
                {"tool_retry": {"max_retries": 3}},
                {"collapse": {"enabled": True}},
                {"loop_detection": {"warn_threshold": 5}},
            ]
        )
        assert result == [
            {"tool_retry": {"max_retries": 3}},
            {"collapse": {"enabled": True}},
            {"loop_detection": {"warn_threshold": 5}},
        ]

    def test_multi_key_dict_raises(self):
        with pytest.raises(ValueError, match="exactly one key"):
            parse_middleware_list([{"a": {}, "b": {}}])

    def test_non_list_raises(self):
        with pytest.raises(ValueError, match="must be a list"):
            parse_middleware_list("loop_detection")

    def test_non_dict_config_raises(self):
        with pytest.raises(ValueError, match="config must be a mapping"):
            parse_middleware_list([{"tool_retry": [1, 2, 3]}])

    def test_invalid_item_type_raises(self):
        with pytest.raises(ValueError, match="expected a mapping"):
            parse_middleware_list([123])


class TestMiddlewareResolution:
    def test_unknown_raises_key_error(self):
        with pytest.raises(KeyError, match="Unknown middleware 'nope'"):
            get_middleware_factory("nope")

    @staticmethod
    def _resolve(name):
        objs = {
            "a": SimpleNamespace(__abt_middleware_must_precede__=["b"], __abt_middleware_must_follow__=[]),
            "b": SimpleNamespace(__abt_middleware_must_precede__=[], __abt_middleware_must_follow__=[]),
            "c": SimpleNamespace(__abt_middleware_must_precede__=[], __abt_middleware_must_follow__=["b"]),
            "x": SimpleNamespace(__abt_middleware_must_precede__=[], __abt_middleware_must_follow__=["y"]),
            "y": SimpleNamespace(__abt_middleware_must_precede__=["x"], __abt_middleware_must_follow__=[]),
            "p": SimpleNamespace(__abt_middleware_must_precede__=["q"], __abt_middleware_must_follow__=[]),
            "q": SimpleNamespace(__abt_middleware_must_precede__=["p"], __abt_middleware_must_follow__=[]),
        }
        return objs.get(name)

    def _names(self, names):
        entries = [{n: {"k": n}} for n in names]
        return [next(iter(e)) for e in order_middleware(entries, resolve=self._resolve)]

    def test_already_ordered_is_unchanged(self):
        assert self._names(["a", "b"]) == ["a", "b"]

    def test_misordered_pair_is_sorted(self):
        assert self._names(["b", "a"]) == ["a", "b"]

    def test_unconstrained_entries_keep_declaration_order(self):
        assert self._names(["u2", "u1", "b", "a"]) == ["u2", "u1", "a", "b"]

    def test_earliest_declared_ready_entry_goes_first(self):
        # ``b`` waits for ``a``, so the unconstrained ``u1`` declared after it is placed first.
        assert self._names(["u2", "b", "u1", "a"]) == ["u2", "u1", "a", "b"]

    def test_constraints_chain_across_entries(self):
        assert self._names(["c", "b", "a"]) == ["a", "b", "c"]

    def test_entry_config_travels_with_its_name(self):
        result = order_middleware([{"b": {"k": 1}}, {"a": {"k": 2}}], resolve=self._resolve)
        assert result == [{"a": {"k": 2}}, {"b": {"k": 1}}]

    def test_ignores_absent_middleware(self):
        assert self._names(["a"]) == ["a"]

    def test_unknown_middleware_is_unconstrained(self):
        assert self._names(["mystery", "b", "a"]) == ["mystery", "a", "b"]

    def test_contradictory_constraints_raise(self):
        with pytest.raises(ValueError, match="ordering conflict.*p, q"):
            self._names(["p", "q"])

    def test_builtin_guardrails_sort_to_their_declared_order(self):
        names = ["rubric", "loop_detection", "token_budget", "compaction", "collapse", "tool_retry"]
        ordered = [next(iter(e)) for e in order_middleware([{n: {}} for n in names])]
        assert ordered.index("collapse") < ordered.index("compaction") < ordered.index("token_budget")
        assert ordered.index("token_budget") < ordered.index("loop_detection") < ordered.index("rubric")


class TestAllMiddlewareNames:
    def test_builtins_registered(self):
        names = all_middleware_names()
        assert "tool_retry" in names
        assert "loop_detection" in names
        assert "compaction" in names
        assert "rubric" in names

    def test_all_builtins(self):
        names = all_middleware_names()
        expected = {
            "code_interpreter",
            "collapse",
            "compaction",
            "loop_detection",
            "model_call_limit",
            "progress_tracker",
            "rubric",
            "run_timeout",
            "token_budget",
            "tool_retry",
        }
        assert expected.issubset(set(names))


class TestMergeMiddlewareLayers:
    def test_override_replaces_by_name(self):
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"tool_retry": {"max_retries": 2}}, {"loop_detection": {"warn_threshold": 5}}]
        override = [{"loop_detection": {"warn_threshold": 3}}]
        result = _merge_middleware_layers(base, override)
        names = [next(iter(e)) for e in result]
        assert names == ["tool_retry", "loop_detection"]
        ld = [e for e in result if "loop_detection" in e]
        assert ld[0]["loop_detection"]["warn_threshold"] == 3

    def test_reconfigured_entry_keeps_base_position(self):
        """Regression: reconfiguring (not disabling) a middleware must not move it to
        the end of the stack — declaration order is the tiebreaker ``order_middleware`` uses
        between middleware that have no constraint between them.
        """
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"model_call_limit": {"max_model_calls": 20}}, {"loop_detection": {"threshold": 3}}]
        override = [{"model_call_limit": {"max_model_calls": 50}}]
        result = _merge_middleware_layers(base, override)
        names = [next(iter(e)) for e in result]
        assert names == ["model_call_limit", "loop_detection"]
        mcl = next(e["model_call_limit"] for e in result if "model_call_limit" in e)
        assert mcl["max_model_calls"] == 50

    def test_new_entries_appended(self):
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"tool_retry": {}}]
        override = [{"rubric": {"max_iterations": 5}}]
        result = _merge_middleware_layers(base, override)
        names = [next(iter(e)) for e in result]
        assert "tool_retry" in names
        assert "rubric" in names

    def test_enabled_false_removes_from_stack(self):
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"tool_retry": {"max_retries": 2}}, {"compaction": {"trigger": 80_000}}]
        override = [{"compaction": {"enabled": False}}]
        result = _merge_middleware_layers(base, override)
        names = [next(iter(e)) for e in result]
        assert "compaction" not in names
        assert "tool_retry" in names

    def test_enabled_false_does_not_add_entry(self):
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"tool_retry": {}}]
        override = [{"nonexistent": {"enabled": False}}]
        result = _merge_middleware_layers(base, override)
        names = [next(iter(e)) for e in result]
        assert "nonexistent" not in names

    def test_unrelated_override_keeps_inherited_field(self):
        """Agent-level override of one field must not drop an unrelated project-level default."""
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"compaction": {"trigger": 0.5}}]
        override = [{"compaction": {"clear_tool_results": True}}]
        result = _merge_middleware_layers(base, override)
        merged = next(e["compaction"] for e in result if "compaction" in e)
        assert merged["trigger"] == 0.5
        assert merged["clear_tool_results"] is True

    def test_duplicate_name_in_same_layer_last_wins(self):
        """Two entries for the same name in one override layer must fold deterministically."""
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"compaction": {"trigger": 0.5}}]
        override = [{"compaction": {"clear_tool_results": True}}, {"compaction": {"truncate_args": True}}]
        result = _merge_middleware_layers(base, override)
        entries = [e for e in result if "compaction" in e]
        assert len(entries) == 1
        merged = entries[0]["compaction"]
        assert merged == {"trigger": 0.5, "clear_tool_results": True, "truncate_args": True}

    def test_duplicate_name_disable_then_reenable_in_same_layer(self):
        """A later re-enable in the same layer wins over an earlier disable."""
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"compaction": {"trigger": 0.5}}]
        override = [{"compaction": {"enabled": False}}, {"compaction": {"clear_tool_results": True}}]
        result = _merge_middleware_layers(base, override)
        entries = [e for e in result if "compaction" in e]
        assert len(entries) == 1
        assert entries[0]["compaction"]["clear_tool_results"] is True

    def test_duplicate_name_enable_then_disable_in_same_layer(self):
        """A later disable in the same layer wins over an earlier override."""
        from abt.middleware.resolver import merge_middleware_layers as _merge_middleware_layers

        base = [{"compaction": {"trigger": 0.5}}]
        override = [{"compaction": {"clear_tool_results": True}}, {"compaction": {"enabled": False}}]
        result = _merge_middleware_layers(base, override)
        names = [next(iter(e)) for e in result]
        assert "compaction" not in names


class TestInjectSubagentBudgetMiddleware:
    def test_injects_model_call_limit_for_subagent(self):
        from abt.runtime.agent_build.agent_config import _inject_subagent_budget_middleware

        decls = [{"tool_retry": {}}]
        result = _inject_subagent_budget_middleware(
            decls, max_model_calls=50, max_total_tokens=None, role="leaf_subagent"
        )
        mmc = [e for e in result if "model_call_limit" in e]
        assert mmc and mmc[0]["model_call_limit"]["max_model_calls"] == 50

    def test_injects_token_budget_for_subagent(self):
        from abt.runtime.agent_build.agent_config import _inject_subagent_budget_middleware

        decls = [{"tool_retry": {}}]
        result = _inject_subagent_budget_middleware(
            decls, max_model_calls=None, max_total_tokens=200000, role="leaf_subagent"
        )
        mtt = [e for e in result if "token_budget" in e]
        assert mtt and mtt[0]["token_budget"]["max_total_tokens"] == 200000

    def test_replaces_inherited_caps_for_subagent(self):
        from abt.runtime.agent_build.agent_config import _inject_subagent_budget_middleware

        decls = [{"model_call_limit": {"max_model_calls": 10}}, {"token_budget": {"max_total_tokens": 5000}}]
        result = _inject_subagent_budget_middleware(
            decls, max_model_calls=12, max_total_tokens=50000, role="leaf_subagent"
        )
        mmc = [e for e in result if "model_call_limit" in e]
        mtt = [e for e in result if "token_budget" in e]
        assert mmc[0]["model_call_limit"]["max_model_calls"] == 12
        assert mtt[0]["token_budget"]["max_total_tokens"] == 50000

    def test_strips_inherited_caps_when_both_none(self):
        from abt.runtime.agent_build.agent_config import _inject_subagent_budget_middleware

        decls = [{"model_call_limit": {"max_model_calls": 10}}, {"tool_retry": {}}]
        result = _inject_subagent_budget_middleware(
            decls, max_model_calls=None, max_total_tokens=None, role="leaf_subagent"
        )
        assert not any("model_call_limit" in e for e in result)

    def test_noop_for_supervisor(self):
        from abt.runtime.agent_build.agent_config import _inject_subagent_budget_middleware

        decls = [{"model_call_limit": {"max_model_calls": 10}}]
        result = _inject_subagent_budget_middleware(decls, max_model_calls=99, max_total_tokens=None, role="supervisor")
        assert result is decls


class TestProjectMiddlewareRenderedAtCompile:
    """``config.middleware`` ``var()``/``env_var()`` render once, strictly, in ``ProjectConfig.from_abt_yaml``."""

    def test_renders_var_with_numeric_coercion(self, tmp_path):
        from abt.project import ProjectConfig

        (tmp_path / "abt.yaml").write_text(
            "config:\n  middleware:\n    - loop_detection: {warn_threshold: \"{{ var('my_threshold') }}\"}\n"
        )
        (tmp_path / "vars.yaml").write_text("my_threshold: '7'\n")
        cfg = ProjectConfig.from_abt_yaml(tmp_path)
        assert cfg.middleware == [{"loop_detection": {"warn_threshold": 7}}]

    def test_cli_vars_override_vars_yaml(self, tmp_path):
        from abt.project import ProjectConfig

        (tmp_path / "abt.yaml").write_text(
            "config:\n  middleware:\n    - loop_detection: {warn_threshold: \"{{ var('my_threshold') }}\"}\n"
        )
        (tmp_path / "vars.yaml").write_text("my_threshold: '7'\n")
        cfg = ProjectConfig.from_abt_yaml(tmp_path, cli_vars={"my_threshold": 3})
        assert cfg.middleware == [{"loop_detection": {"warn_threshold": 3}}]

    def test_missing_var_is_compile_error(self, tmp_path):
        from abt.exceptions import ProjectConfigError
        from abt.project import ProjectConfig

        (tmp_path / "abt.yaml").write_text(
            "config:\n  middleware:\n    - loop_detection: {warn_threshold: \"{{ var('nope') }}\"}\n"
        )
        with pytest.raises(ProjectConfigError, match="nope"):
            ProjectConfig.from_abt_yaml(tmp_path)

    def test_env_var_kept_verbatim_in_config_and_resolved_at_agent_build(self, tmp_path, monkeypatch):
        """Middleware ``env_var()`` may carry secrets: never resolved into the manifest."""
        from abt.project import ProjectConfig
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations
        from abt.runtime.agent_node import AgentNode

        template = "{{ env_var('ABT_TEST_MW_THRESHOLD', '5', type='int') }}"
        (tmp_path / "abt.yaml").write_text(
            f'config:\n  middleware:\n    - loop_detection:\n        warn_threshold: "{template}"\n'
        )
        monkeypatch.setenv("ABT_TEST_MW_THRESHOLD", "9")
        cfg = ProjectConfig.from_abt_yaml(tmp_path)
        assert cfg.middleware == [{"loop_detection": {"warn_threshold": template}}]

        node = AgentNode(
            name="a", description="d", source_path=tmp_path / "a.md", agent_dir=tmp_path, system_prompt="x"
        )
        assert _resolve_middleware_declarations(node, cfg) == [
            {"steering": {}},
            {"loop_detection": {"warn_threshold": 9}},
        ]

    def test_bad_env_var_type_raises_at_agent_build(self, tmp_path, monkeypatch):
        from abt.context import EnvVarError
        from abt.project import ProjectConfig
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations
        from abt.runtime.agent_node import AgentNode

        monkeypatch.setenv("ABT_TEST_MW_THRESHOLD", "not-a-number")
        (tmp_path / "abt.yaml").write_text(
            "config:\n  middleware:\n    - loop_detection:\n        warn_threshold: "
            "\"{{ env_var('ABT_TEST_MW_THRESHOLD', '5', type='int') }}\"\n"
        )
        cfg = ProjectConfig.from_abt_yaml(tmp_path)
        node = AgentNode(
            name="a", description="d", source_path=tmp_path / "a.md", agent_dir=tmp_path, system_prompt="x"
        )
        with pytest.raises(EnvVarError):
            _resolve_middleware_declarations(node, cfg)


class TestResolveMiddlewareDeclarationsWithSources:
    """The provenance-tracking sibling used by ``abt config show --middleware``.

    Must stay behaviorally identical to ``_resolve_middleware_declarations``
    (same merge calls) while also reporting which layer set each entry.
    """

    def _node(self, tmp_path, middleware):
        from abt.runtime.agent_node import AgentNode

        return AgentNode(
            name="a",
            description="d",
            system_prompt="s",
            raw_system_prompt="s",
            agent_dir=tmp_path,
            source_path=tmp_path / "a.md",
            middleware=middleware,
        )

    def test_contradictory_constraints_raise_coded_runtime_error(self, tmp_path, monkeypatch):
        from abt.exceptions import RuntimeExecutionError
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations

        (tmp_path / "middlewares").mkdir()
        for name, other in (("first", "second"), ("second", "first")):
            (tmp_path / "middlewares" / f"{name}.py").write_text(
                "from abt.middleware import middleware\n\n\n"
                f'@middleware("{name}", must_precede=["{other}"])\n'
                f"def {name}_factory(config, ctx):\n"
                "    return []\n",
                encoding="utf-8",
            )
        monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
        node = self._node(tmp_path, [{"first": {}}, {"second": {}}])
        with pytest.raises(RuntimeExecutionError, match="ordering conflict") as exc:
            _resolve_middleware_declarations(node, None)
        assert exc.value.code == "E_MIDDLEWARE_ORDERING"

    def test_tracks_source_per_layer(self, tmp_path):
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations_with_sources

        class _PC:
            middleware = [{"tool_retry": {"max_retries": 2}}, {"token_budget": {"max_total_tokens": 1000}}]

        node = self._node(tmp_path, [{"model_call_limit": {"max_model_calls": 5}}])
        stack, sources = _resolve_middleware_declarations_with_sources(
            node,
            _PC(),
            entry_middleware_override=[{"loop_detection": {"warn_threshold": 3}}],
        )
        names = {next(iter(e)) for e in stack}
        assert names == {"steering", "tool_retry", "token_budget", "loop_detection", "model_call_limit"}
        assert sources["steering"] == "framework default"
        assert sources["tool_retry"] == "abt.yaml"
        assert sources["token_budget"] == "abt.yaml"
        assert sources["loop_detection"] == "entry agent"
        assert sources["model_call_limit"] == "agent frontmatter"

    @pytest.mark.parametrize("layer", ["project", "agent"])
    def test_steering_is_on_for_every_agent_and_any_layer_turns_it_off(self, tmp_path, layer):
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations_with_sources

        off = [{"steering": {"enabled": False}}]

        class _PC:
            middleware = off if layer == "project" else None

        node = self._node(tmp_path, off if layer == "agent" else None)
        stack, sources = _resolve_middleware_declarations_with_sources(node, _PC())
        assert stack == []
        assert "steering" not in sources

        stack, sources = _resolve_middleware_declarations_with_sources(self._node(tmp_path, None), None)
        assert stack == [{"steering": {}}]
        assert sources == {"steering": "framework default"}

    def _resolve_later_stage(self, tmp_path, *, frontmatter=None, project=None):
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations_with_sources
        from abt.runtime.effective_config import GuardrailContext, guardrail_context_scope

        class _PC:
            middleware = project

        with guardrail_context_scope(GuardrailContext(downstream_stage=True)):
            return _resolve_middleware_declarations_with_sources(self._node(tmp_path, frontmatter), _PC())

    def test_a_later_workflow_stage_starts_without_steering(self, tmp_path):
        stack, sources = self._resolve_later_stage(tmp_path)
        assert stack == []
        assert "steering" not in sources

    @pytest.mark.parametrize(("where", "label"), [("frontmatter", "agent frontmatter"), ("project", "abt.yaml")])
    def test_a_later_workflow_stage_steers_when_a_layer_declares_it(self, tmp_path, where, label):
        declared = [{"steering": {}}]
        stack, sources = self._resolve_later_stage(
            tmp_path,
            frontmatter=declared if where == "frontmatter" else None,
            project=declared if where == "project" else None,
        )
        assert stack == [{"steering": {}}]
        assert sources == {"steering": label}

    def test_an_agent_can_turn_off_the_steering_a_project_declares_for_every_stage(self, tmp_path):
        stack, _ = self._resolve_later_stage(
            tmp_path, frontmatter=[{"steering": {"enabled": False}}], project=[{"steering": {}}]
        )
        assert stack == []

    def test_steering_declared_after_the_budget_hooks_is_still_ordered_before_them(self, tmp_path):
        stack, _ = self._resolve_later_stage(
            tmp_path, frontmatter=[{"loop_detection": {"warn_threshold": 3}}, {"steering": {}}]
        )
        assert [next(iter(e)) for e in stack] == ["steering", "loop_detection"]

    def test_enabled_false_override_drops_source(self, tmp_path):
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations_with_sources

        class _PC:
            middleware = [{"tool_retry": {"max_retries": 2}}]

        node = self._node(tmp_path, [{"tool_retry": {"enabled": False}}])
        stack, sources = _resolve_middleware_declarations_with_sources(node, _PC())
        assert not any("tool_retry" in e for e in stack)
        assert "tool_retry" not in sources

    def test_matches_plain_resolver_output(self, tmp_path):
        """Same inputs must produce the same resolved stack as the non-tracking function."""
        from abt.runtime.agent_build.agent_config import (
            _resolve_middleware_declarations,
            _resolve_middleware_declarations_with_sources,
        )

        class _PC:
            middleware = [{"tool_retry": {"max_retries": 2}}]

        node = self._node(tmp_path, [{"model_call_limit": {"max_model_calls": 5}}])
        plain = _resolve_middleware_declarations(node, _PC())
        tracked, _ = _resolve_middleware_declarations_with_sources(node, _PC())
        assert plain == tracked


class TestValidateProjectMiddleware:
    """Project-level config.middleware is checked for unknown names and config at compile time;
    ordering is resolved by abt (``order_middleware``), so a misordered list is not an error."""

    def _write_abt_yaml(self, tmp_path, middleware: list[dict]) -> None:
        import yaml

        (tmp_path / "abt.yaml").write_text(yaml.dump({"config": {"middleware": middleware}}))

    def test_misordered_project_middleware_compiles(self, tmp_path):
        from abt.artifacts.compile_workflow.phase_agents import _validate_project_middleware
        from abt.project import ProjectConfig

        self._write_abt_yaml(tmp_path, [{"loop_detection": {}}, {"collapse": {}}])
        _validate_project_middleware(tmp_path, ProjectConfig.from_abt_yaml(tmp_path))  # must not raise

    def test_unknown_project_middleware_name_still_raises(self, tmp_path):
        from abt.artifacts.compile_workflow.phase_agents import _validate_project_middleware
        from abt.exceptions import CompilationError
        from abt.project import ProjectConfig

        self._write_abt_yaml(tmp_path, [{"not_a_real_middleware": {}}])
        with pytest.raises(CompilationError, match="unknown middleware"):
            _validate_project_middleware(tmp_path, ProjectConfig.from_abt_yaml(tmp_path))


class TestFullMiddlewareCascadeValidation:
    """The merged project + agent stack is what each agent runs. abt sorts it by the middleware's
    own constraints, so compile only fails when project-local constraints contradict each other."""

    def _write_project(
        self,
        tmp_path,
        *,
        project_middleware: list[dict],
        agent_middleware: list[dict] | None,
    ) -> None:
        import yaml

        (tmp_path / "agents").mkdir()
        agent_frontmatter = {"name": "a", "description": "d"}
        if agent_middleware is not None:
            agent_frontmatter["middleware"] = agent_middleware
        (tmp_path / "agents" / "a.md").write_text(
            "---\n" + yaml.dump(agent_frontmatter) + "---\n\nBody.", encoding="utf-8"
        )
        (tmp_path / "abt.yaml").write_text(yaml.dump({"config": {"middleware": project_middleware}}))

    def test_agent_override_after_loop_detection_compiles(self, tmp_path):
        from abt.artifacts import compile_manifest

        self._write_project(
            tmp_path,
            project_middleware=[{"token_budget": {"max_total_tokens": 1000}}, {"loop_detection": {}}],
            agent_middleware=[{"model_call_limit": {"max_model_calls": 3}}],
        )
        compile_manifest(tmp_path)  # must not raise

    def test_malformed_project_entry_is_an_invalid_declaration_not_an_ordering_error(self, tmp_path):
        import yaml

        from abt.artifacts import compile_manifest
        from abt.exceptions import CompilationError

        (tmp_path / "agents").mkdir()
        (tmp_path / "agents" / "a.md").write_text("---\nname: a\ndescription: d\n---\n\nBody.", encoding="utf-8")
        (tmp_path / "abt.yaml").write_text(
            yaml.dump({"config": {"middleware": [{"tool_retry": {}, "loop_detection": {}}]}})
        )
        with pytest.raises(CompilationError, match="exactly one key") as exc:
            compile_manifest(tmp_path)
        assert exc.value.code == "E_INVALID_MIDDLEWARE"

    def test_no_middleware_declared_anywhere_is_fine(self, tmp_path):
        from abt.artifacts import compile_manifest

        self._write_project(tmp_path, project_middleware=[], agent_middleware=None)
        compile_manifest(tmp_path)  # must not raise

    def test_project_local_middleware_is_sorted_by_its_constraint(self, tmp_path):
        """compile resolves project-local middlewares/*.py, so ``call_counter``'s
        ``must_follow=["loop_detection"]`` is honoured across the project/agent layers."""
        import yaml

        from abt.artifacts import compile_manifest

        (tmp_path / "agents").mkdir()
        (tmp_path / "middlewares").mkdir()
        (tmp_path / "middlewares" / "call_counter.py").write_text(
            "from abt.middleware import middleware\n\n\n"
            '@middleware("call_counter", must_follow=["loop_detection"])\n'
            "def call_counter_factory(config, ctx):\n"
            "    return []\n",
            encoding="utf-8",
        )
        (tmp_path / "abt.yaml").write_text(yaml.dump({"config": {"middleware": [{"call_counter": {}}]}}))
        (tmp_path / "agents" / "a.md").write_text(
            "---\nname: a\ndescription: d\nmiddleware:\n  - loop_detection: {}\n---\n\nBody.",
            encoding="utf-8",
        )
        compile_manifest(tmp_path)  # must not raise

    def test_contradictory_project_local_constraints_fail_compile(self, tmp_path):
        from abt.artifacts import compile_manifest
        from abt.exceptions import CompilationError

        (tmp_path / "agents").mkdir()
        (tmp_path / "middlewares").mkdir()
        for name, other in (("first", "second"), ("second", "first")):
            (tmp_path / "middlewares" / f"{name}.py").write_text(
                "from abt.middleware import middleware\n\n\n"
                f'@middleware("{name}", must_precede=["{other}"])\n'
                f"def {name}_factory(config, ctx):\n"
                "    return []\n",
                encoding="utf-8",
            )
        (tmp_path / "agents" / "a.md").write_text(
            "---\nname: a\ndescription: d\nmiddleware:\n  - first: {}\n  - second: {}\n---\n\nBody.",
            encoding="utf-8",
        )
        with pytest.raises(CompilationError, match="ordering conflict") as exc:
            compile_manifest(tmp_path)
        assert exc.value.code == "E_MIDDLEWARE_ORDERING"


class TestWrapMiddleware:
    """wrap_middleware lets a real LangChain (or any other) middleware class be
    registered with no hand-written factory function."""

    def test_wraps_a_real_langchain_middleware_class(self):
        from langchain.agents.middleware import PIIMiddleware

        from abt.middleware import FactoryContext, wrap_middleware

        factory = wrap_middleware("pii_guard_test", PIIMiddleware, valid_keys=frozenset({"pii_type", "strategy"}))
        result = factory({"pii_type": "email", "strategy": "redact"}, FactoryContext())
        assert len(result) == 1
        assert isinstance(result[0], PIIMiddleware)

    def test_wrapped_middleware_is_discoverable_via_providers_dir(self, tmp_path):
        """The wrapped factory must be assignable to a module-level name and
        actually discovered through the same providers_dir path real projects use."""
        from abt.middleware import FactoryContext, get_middleware_factory

        (tmp_path / "pii_guard.py").write_text(
            "from langchain.agents.middleware import PIIMiddleware\n"
            "from abt.middleware import wrap_middleware\n\n"
            'pii_guard = wrap_middleware("pii_guard_disc_test", PIIMiddleware, '
            'valid_keys=frozenset({"pii_type"}))\n',
            encoding="utf-8",
        )
        factory = get_middleware_factory("pii_guard_disc_test", providers_dir=tmp_path)
        result = factory({"pii_type": "email"}, FactoryContext())
        from langchain.agents.middleware import PIIMiddleware

        assert isinstance(result[0], PIIMiddleware)

    def test_custom_build_receives_factory_context(self):
        """A build= override gets the real FactoryContext, e.g. for model-consuming middleware."""
        from abt.middleware import FactoryContext, wrap_middleware

        seen_ctx = {}

        class _FakeMW:
            def __init__(self, model):
                self.model = model

        def _build(config, ctx):
            seen_ctx["model_id"] = ctx.model_id
            return [_FakeMW(model=config.get("model"))]

        factory = wrap_middleware("custom_build_test", _FakeMW, build=_build)
        result = factory({"model": "m1"}, FactoryContext(model_id="test-model"))
        assert seen_ctx["model_id"] == "test-model"
        assert result[0].model == "m1"


STEERING = {"steering": {}}


class TestWorkflowTokenBudgetScopeLayer:
    """A workflow's ``token_budget_scope`` ranks above ``abt.yaml`` and below the agent's own ``scope:``."""

    class _PC:
        def __init__(self, middleware):
            self.middleware = middleware

    def _resolve(self, tmp_path, *, project, agent, workflow_scope):
        from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations
        from abt.runtime.agent_node import AgentNode
        from abt.runtime.effective_config import GuardrailContext, guardrail_context_scope

        node = AgentNode(
            name="a",
            description="d",
            system_prompt="s",
            raw_system_prompt="s",
            agent_dir=tmp_path,
            source_path=tmp_path / "a.md",
            middleware=agent,
        )
        with guardrail_context_scope(GuardrailContext(token_budget_scope=workflow_scope)):
            return _resolve_middleware_declarations(node, self._PC(project))

    def test_fills_the_scope_of_a_declared_token_budget(self, tmp_path):
        out = self._resolve(
            tmp_path, project=None, agent=[{"token_budget": {"max_total_tokens": 100}}], workflow_scope="thread"
        )
        assert out == [STEERING, {"token_budget": {"max_total_tokens": 100, "scope": "thread"}}]

    def test_beats_the_project_wide_scope(self, tmp_path):
        project = [{"token_budget": {"max_total_tokens": 100, "scope": "thread"}}]
        out = self._resolve(tmp_path, project=project, agent=None, workflow_scope="run")
        assert out == [STEERING, {"token_budget": {"max_total_tokens": 100, "scope": "run"}}]

    def test_loses_to_the_agents_own_scope(self, tmp_path):
        agent = [{"token_budget": {"max_total_tokens": 100, "scope": "run"}}]
        out = self._resolve(tmp_path, project=None, agent=agent, workflow_scope="thread")
        assert out == [STEERING, {"token_budget": {"max_total_tokens": 100, "scope": "run"}}]

    def test_never_adds_a_token_budget_the_agent_did_not_declare(self, tmp_path):
        """An appended entry would land after ``loop_detection`` and break the declared ordering."""
        agent = [{"loop_detection": {"warn_threshold": 3}}]
        out = self._resolve(tmp_path, project=None, agent=agent, workflow_scope="thread")
        assert out == [STEERING, {"loop_detection": {"warn_threshold": 3}}]

    def test_no_workflow_scope_leaves_the_stack_untouched(self, tmp_path):
        agent = [{"token_budget": {"max_total_tokens": 100}}]
        out = self._resolve(tmp_path, project=None, agent=agent, workflow_scope=None)
        assert out == [STEERING, {"token_budget": {"max_total_tokens": 100}}]

    def test_a_token_budget_with_no_options_still_gets_the_scope(self, tmp_path):
        out = self._resolve(tmp_path, project=[{"token_budget": None}], agent=None, workflow_scope="thread")
        assert out == [STEERING, {"token_budget": {"scope": "thread"}}]
