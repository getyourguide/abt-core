"""``abt compile`` rejects a ``recursion_limit`` that can't fit ``model_call_limit.max_model_calls`` round-trips.

The floor is enforced at compile time, so a config that cannot fit its round-trips never compiles.
See :mod:`abt.runtime.recursion_floor`.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from abt.artifacts import compile_manifest
from abt.exceptions import RecursionLimitConfigError
from abt.infra.llm.token_budget_middleware import AbtModelCallLimitMiddleware
from abt.runtime.agent_factory import create_agent_from_config
from abt.runtime.config import AgentConfig
from abt.runtime.recursion_floor import charged_recursion_limit, round_trip_node_count

_MARGIN = 10


class _WrapsToolCalls(AgentMiddleware):
    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        return handler(request)


class _FakeModel(BaseChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> _FakeModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    @property
    def _llm_type(self) -> str:
        return "fake"


def _write_project(
    root: Path, *, agent_frontmatter: dict[str, Any], extra_agents: dict[str, str] | None = None
) -> None:
    (root / "agents").mkdir()
    frontmatter = dict(agent_frontmatter)
    scoped = {"recursion_limit": frontmatter.pop("recursion_limit")} if "recursion_limit" in frontmatter else {}
    (root / "abt.yaml").write_text(
        yaml.dump({"config": {}, "agents": {"a": {"config": scoped}} if scoped else {}}), encoding="utf-8"
    )
    front = yaml.dump({"name": "a", "description": "d", **frontmatter})
    (root / "agents" / "a.md").write_text(f"---\n{front}---\n\nBody.", encoding="utf-8")
    for name, text in (extra_agents or {}).items():
        (root / "agents" / f"{name}.md").write_text(text, encoding="utf-8")


def _build(declarations: list[dict[str, Any]], tmp_path: Path, *, recursion_limit: int | None = None) -> Any:
    model = _FakeModel()
    config = AgentConfig(
        name="real", system_prompt="s", middleware_declarations=declarations, recursion_limit=recursion_limit
    )
    with (
        patch("abt.runtime.agent_factory.get_model", lambda *a, **k: model),
        patch("abt.runtime.middleware_builder.get_model", lambda *a, **k: model),
        patch("abt.runtime.agent_factory.get_project_root", lambda: tmp_path),
    ):
        return create_agent_from_config(config, run_results_dir=tmp_path / "run_results")


def _real_node_count(declarations: list[dict[str, Any]], tmp_path: Path) -> int:
    """Nodes per round-trip in the graph ``create_agent_from_config`` actually builds."""
    agent = _build(declarations, tmp_path)
    return sum(1 for n in agent.nodes if n in ("model", "tools") or n.endswith((".before_model", ".after_model")))


class TestRoundTripNodeCount:
    def test_counts_model_node_and_each_hook(self):
        mw = [AbtModelCallLimitMiddleware(run_limit=5, exit_behavior="end")]
        assert round_trip_node_count(mw, has_tools=False) == 3  # model + before_model + after_model

    def test_tools_node_when_agent_has_tools(self):
        assert round_trip_node_count([], has_tools=True) == 2

    def test_tool_call_wrapper_adds_tools_node_to_a_toolless_agent(self):
        assert round_trip_node_count([_WrapsToolCalls()], has_tools=False) == 2

    def test_bare_agent_is_one_node(self):
        assert round_trip_node_count([], has_tools=False) == 1


class TestFrameworkOwnedHooks:
    """``steering`` is on for every agent; its graph nodes are not charged to the configured ``recursion_limit``."""

    DECLARED = [{"model_call_limit": {"max_model_calls": 7}}]

    def test_the_count_of_a_declared_stack_ignores_them(self, tmp_path):
        from abt.infra.llm.steering_middleware import SteeringMiddleware

        graph = _build([{"steering": {}}, *self.DECLARED], tmp_path)
        assert sum(1 for n in graph.nodes if n.startswith("SteeringMiddleware.")) == 2

        mw = [SteeringMiddleware(), AbtModelCallLimitMiddleware(run_limit=5, exit_behavior="end")]
        assert round_trip_node_count(mw, has_tools=False) == 3
        assert round_trip_node_count(mw, has_tools=False, framework=True) == 5

    def test_the_bound_limit_is_widened_by_their_nodes(self, tmp_path):
        own = _real_node_count(self.DECLARED, tmp_path)
        plain = _build(self.DECLARED, tmp_path / "plain", recursion_limit=100)
        steered = _build([{"steering": {}}, *self.DECLARED], tmp_path / "steered", recursion_limit=100)

        assert plain.config["recursion_limit"] == 100
        assert steered.config["recursion_limit"] == math.ceil(100 * (own + 2) / own)

    def test_a_stack_without_them_keeps_its_limit(self):
        assert charged_recursion_limit(150, [AbtModelCallLimitMiddleware(run_limit=5)], has_tools=True) == 150


class TestCompileRejectsLowRecursionLimit:
    def test_fails_compile_with_the_minimum_to_set(self, tmp_path):
        _write_project(
            tmp_path,
            agent_frontmatter={"recursion_limit": 20, "middleware": [{"model_call_limit": {"max_model_calls": 300}}]},
        )
        with pytest.raises(RecursionLimitConfigError) as exc_info:
            compile_manifest(tmp_path)

        assert exc_info.value.code == "E_RECURSION_LIMIT_TOO_LOW"
        assert "Agent 'a'" in str(exc_info.value)
        assert f"recursion_limit >= {300 * 3 + _MARGIN}" in str(exc_info.value)

    def test_hint_links_the_published_loop_detection_page(self, tmp_path):
        _write_project(
            tmp_path,
            agent_frontmatter={"recursion_limit": 20, "middleware": [{"model_call_limit": {"max_model_calls": 300}}]},
        )
        with pytest.raises(RecursionLimitConfigError) as exc_info:
            compile_manifest(tmp_path)

        # A pip install has no docs/ directory, so the hint must point at the published page.
        assert "https://getyourguide.github.io/abt-core/guides/loop-detection/" in exc_info.value.hint

    def test_exact_floor_compiles_and_one_below_does_not(self, tmp_path):
        floor = 300 * 3 + _MARGIN
        mw = [{"model_call_limit": {"max_model_calls": 300}}]
        _write_project(tmp_path, agent_frontmatter={"recursion_limit": floor, "middleware": mw})
        compile_manifest(tmp_path)

        (tmp_path / "abt.yaml").write_text(
            yaml.dump({"config": {}, "agents": {"a": {"config": {"recursion_limit": floor - 1}}}}), encoding="utf-8"
        )
        with pytest.raises(RecursionLimitConfigError):
            compile_manifest(tmp_path)

    def test_frontmatter_recursion_limit_is_checked_against_the_agents_own_run_limit(self, tmp_path):
        floor = 300 * 3 + _MARGIN
        mw = [{"model_call_limit": {"max_model_calls": 300}}]
        (tmp_path / "agents").mkdir()
        (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
        agent = tmp_path / "agents" / "a.md"

        def write(limit: int) -> None:
            front = yaml.dump({"name": "a", "description": "d", "recursion_limit": limit, "middleware": mw})
            agent.write_text(f"---\n{front}---\n\nBody.", encoding="utf-8")

        write(floor)
        compile_manifest(tmp_path)

        write(floor - 1)
        with pytest.raises(RecursionLimitConfigError) as exc_info:
            compile_manifest(tmp_path)
        assert exc_info.value.code == "E_RECURSION_LIMIT_TOO_LOW"

    def test_agent_without_run_limit_is_not_checked(self, tmp_path):
        _write_project(tmp_path, agent_frontmatter={"recursion_limit": 1})
        compile_manifest(tmp_path)

    def test_supervisor_pays_for_its_tools_node(self, tmp_path):
        """A supervisor always has the ``task`` tool, so a tool-less one still has a ``tools`` node."""
        worker = "---\nname: worker\ndescription: d\n---\n\nBody."
        _write_project(
            tmp_path,
            agent_frontmatter={
                "subagents": [{"name": "worker"}],
                "recursion_limit": 5 * 4 + _MARGIN - 1,
                "middleware": [{"model_call_limit": {"max_model_calls": 5}}],
            },
            extra_agents={"worker": worker},
        )
        with pytest.raises(RecursionLimitConfigError, match=r"costs 4 LangGraph steps"):
            compile_manifest(tmp_path)

    def test_project_level_run_limit_is_checked_for_the_entry_agent(self, tmp_path):
        _write_project(tmp_path, agent_frontmatter={"recursion_limit": 20})
        (tmp_path / "abt.yaml").write_text(
            yaml.dump({"config": {"middleware": [{"model_call_limit": {"max_model_calls": 300}}]}}), encoding="utf-8"
        )
        with pytest.raises(RecursionLimitConfigError, match="Agent 'a'"):
            compile_manifest(tmp_path)

    def test_run_limit_from_unset_env_var_is_skipped(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ABT_TEST_RUN_LIMIT_UNSET", raising=False)
        _write_project(
            tmp_path,
            agent_frontmatter={
                "recursion_limit": 20,
                "middleware": [{"model_call_limit": {"max_model_calls": "{{ env_var('ABT_TEST_RUN_LIMIT_UNSET') }}"}}],
            },
        )
        compile_manifest(tmp_path)


class TestSubagentRole:
    """A delegated agent is checked with the subagent limit, and — since ``abt run -s NAME`` runs any agent
    as an entry — with the top-level one too."""

    _LEAF = "---\nname: leaf\ndescription: d\n---\n\nBody."

    def _project(
        self,
        root: Path,
        *,
        subagent_limit: int,
        top_limit: int = 2000,
        reference: dict[str, Any] | None = None,
    ) -> None:
        _write_project(
            root,
            agent_frontmatter={"subagents": [{"name": "leaf", **(reference or {})}]},
            extra_agents={"leaf": self._LEAF},
        )
        (root / "abt.yaml").write_text(
            yaml.dump(
                {
                    "agents": {"a": {"config": {"recursion_limit": 2000}}},
                    "config": {
                        "recursion_limit": top_limit,
                        "default_subagent_recursion_limit": subagent_limit,
                        "middleware": [{"model_call_limit": {"max_model_calls": 80}}],
                    },
                }
            ),
            encoding="utf-8",
        )

    def test_subagent_that_fits_both_limits_compiles(self, tmp_path):
        self._project(tmp_path, subagent_limit=80 * 3 + _MARGIN)
        compile_manifest(tmp_path)

    def test_subagent_below_the_subagent_limit_fails_compile(self, tmp_path):
        self._project(tmp_path, subagent_limit=100)
        with pytest.raises(RecursionLimitConfigError, match="Agent 'leaf'"):
            compile_manifest(tmp_path)

    def test_per_reference_recursion_limit_is_the_one_checked(self, tmp_path):
        self._project(tmp_path, subagent_limit=80 * 3 + _MARGIN, reference={"recursion_limit": 100})
        with pytest.raises(RecursionLimitConfigError, match=r"recursion_limit=100 "):
            compile_manifest(tmp_path)

    def test_delegated_agent_is_also_checked_as_an_entry(self, tmp_path):
        """``abt run -s leaf`` (or a workflow node) builds it with the top-level limit, which can be lower."""
        self._project(tmp_path, subagent_limit=80 * 3 + _MARGIN, top_limit=100)
        with pytest.raises(RecursionLimitConfigError, match=r"Agent 'leaf': recursion_limit=100 "):
            compile_manifest(tmp_path)


class TestMatchesTheBuiltGraph:
    """The compile-time count is the one LangGraph charges: floor ``- 1`` fails, floor passes."""

    @pytest.mark.parametrize(
        "extra",
        [
            [],
            [{"loop_detection": {}}],
            [{"tool_call_limit": {"read_file": 1}}],
            [{"todo_list": {}}],
        ],
        ids=["model_call_limit-only", "loop_detection", "tool_call_limit", "todo_list"],
    )
    def test_compile_floor_equals_built_graph_floor(self, tmp_path, extra):
        run_limit = 7
        declarations = [{"model_call_limit": {"max_model_calls": run_limit}}, *extra]
        floor = run_limit * _real_node_count(declarations, tmp_path) + _MARGIN

        ok, bad = tmp_path / "ok", tmp_path / "bad"
        for root, limit in ((ok, floor), (bad, floor - 1)):
            root.mkdir()
            _write_project(root, agent_frontmatter={"recursion_limit": limit, "middleware": declarations})

        compile_manifest(ok)
        with pytest.raises(RecursionLimitConfigError):
            compile_manifest(bad)


def _write_single_agent_project(root: Path, *, recursion_limit: int, run_limit: Any, extra_config: dict | None = None):
    root.mkdir(exist_ok=True)
    (root / "agents").mkdir(exist_ok=True)
    (root / "abt.yaml").write_text(
        yaml.dump({"config": extra_config or {}, "agents": {"a": {"config": {"recursion_limit": recursion_limit}}}}),
        encoding="utf-8",
    )
    front = yaml.dump(
        {
            "name": "a",
            "description": "d",
            "middleware": [{"model_call_limit": {"max_model_calls": run_limit}}],
        }
    )
    (root / "agents" / "a.md").write_text(f"---\n{front}---\n\nBody.", encoding="utf-8")


class TestCacheHitIsRechecked:
    """Env values read by middleware config are not in the cache fingerprint,
    so a cache hit must not trust the compile that wrote it."""

    _RUN_LIMIT = "{{ env_var('ABT_TEST_RUN_LIMIT') }}"

    def test_compile_manifest_hit_rechecks_after_env_change(self, tmp_path, monkeypatch):
        _write_single_agent_project(tmp_path, recursion_limit=20, run_limit=self._RUN_LIMIT)
        monkeypatch.setenv("ABT_TEST_RUN_LIMIT", "1")
        compile_manifest(tmp_path)

        monkeypatch.setenv("ABT_TEST_RUN_LIMIT", "300")
        with pytest.raises(RecursionLimitConfigError, match="Agent 'a'"):
            compile_manifest(tmp_path)

    def test_unset_env_var_at_first_compile_is_checked_once_it_is_set(self, tmp_path, monkeypatch):
        _write_single_agent_project(tmp_path, recursion_limit=20, run_limit=self._RUN_LIMIT)
        monkeypatch.delenv("ABT_TEST_RUN_LIMIT", raising=False)
        compile_manifest(tmp_path)

        monkeypatch.setenv("ABT_TEST_RUN_LIMIT", "300")
        with pytest.raises(RecursionLimitConfigError):
            compile_manifest(tmp_path)

    @pytest.mark.parametrize("stateless", [False, True], ids=["partial-parse", "stateless"])
    def test_compile_enriched_manifest_hit_rechecks(self, tmp_path, monkeypatch, stateless):
        from abt.commands.compile import compile_enriched_manifest

        _write_single_agent_project(tmp_path, recursion_limit=20, run_limit=self._RUN_LIMIT)
        monkeypatch.setenv("ABT_TEST_RUN_LIMIT", "1")
        compile_enriched_manifest(tmp_path, live=False, stateless=stateless)

        monkeypatch.setenv("ABT_TEST_RUN_LIMIT", "300")
        with pytest.raises(RecursionLimitConfigError, match="Agent 'a'"):
            compile_enriched_manifest(tmp_path, live=False, stateless=stateless)


class TestConfigComesFromTheManifest:
    def test_a_manifest_already_active_in_the_process_does_not_supply_the_config(self, tmp_path):
        """``abt docs serve``/watch recompile in a process that holds the previous manifest."""
        from abt.runtime.project_runtime import set_process_default_manifest

        old, new = tmp_path / "old", tmp_path / "new"
        old.mkdir()
        _write_single_agent_project(old, recursion_limit=2000, run_limit=1)
        # project-level run_limit, which only the new manifest's project_config carries
        _write_single_agent_project(new, recursion_limit=20, run_limit=5)
        (new / "agents" / "a.md").write_text("---\nname: a\ndescription: d\n---\n\nBody.", encoding="utf-8")
        (new / "abt.yaml").write_text(
            yaml.dump(
                {"config": {"recursion_limit": 20, "middleware": [{"model_call_limit": {"max_model_calls": 300}}]}}
            ),
            encoding="utf-8",
        )

        set_process_default_manifest(compile_manifest(old))
        try:
            with pytest.raises(RecursionLimitConfigError, match="Agent 'a'"):
                compile_manifest(new)
        finally:
            set_process_default_manifest(None)


class TestSupervisorSkills:
    """``create_deep_agent`` adds its own ``SkillsMiddleware`` (a ``before_model`` hook) to a supervisor."""

    def _project(self, root: Path, *, recursion_limit: int, skills: bool) -> None:
        worker = "---\nname: w\ndescription: d\n---\n\nBody."
        front: dict[str, Any] = {
            "subagents": [{"name": "w"}],
            "middleware": [{"model_call_limit": {"max_model_calls": 5}}],
        }
        if skills:
            front["skills"] = ["foo"]
        _write_project(root, agent_frontmatter=front, extra_agents={"w": worker})
        (root / "abt.yaml").write_text(
            yaml.dump(
                {
                    "paths": {"skills": ["team_skills"]},
                    "agents": {"a": {"config": {"recursion_limit": recursion_limit}}},
                }
            ),
            encoding="utf-8",
        )
        skill = root / "team_skills" / "foo"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: foo\ndescription: d\n---\n\nDo foo.", encoding="utf-8")

    def test_skills_hook_is_one_more_node(self, tmp_path):
        self._project(tmp_path, recursion_limit=5 * 5 + _MARGIN - 1, skills=True)
        with pytest.raises(RecursionLimitConfigError, match=r"costs 5 LangGraph steps"):
            compile_manifest(tmp_path)

    def test_floor_with_skills_compiles(self, tmp_path):
        self._project(tmp_path, recursion_limit=5 * 5 + _MARGIN, skills=True)
        compile_manifest(tmp_path)

    def test_without_skills_the_supervisor_costs_one_less(self, tmp_path):
        self._project(tmp_path, recursion_limit=5 * 4 + _MARGIN, skills=False)
        compile_manifest(tmp_path)

    def test_node_count_adds_the_deepagents_skills_hook(self):
        assert round_trip_node_count([], has_tools=True, deepagents_skills=True) == 3


class TestAgentsThatCannotBeVerified:
    def test_stack_that_fails_to_build_does_not_fail_compile(self, tmp_path, caplog):
        """The stack is built from stand-ins, so a failure there says nothing about the config."""
        _write_project(
            tmp_path,
            agent_frontmatter={
                "recursion_limit": 20,
                "middleware": [{"boom": {}}, {"model_call_limit": {"max_model_calls": 300}}],
            },
        )
        (tmp_path / "middlewares").mkdir()
        (tmp_path / "middlewares" / "boom.py").write_text(
            "from abt.middleware import middleware\n\n\n"
            '@middleware("boom")\n'
            "def boom_factory(config, ctx):\n"
            '    raise RuntimeError("needs a live service")\n',
            encoding="utf-8",
        )
        with caplog.at_level("WARNING"):
            compile_manifest(tmp_path)

        assert "Could not check recursion_limit for 'a'" in caplog.text
        assert "needs a live service" in caplog.text

    def test_selective_compile_checks_only_the_selected_agents(self, tmp_path):
        bad = "---\nname: bad\ndescription: d\nrecursion_limit: 20\nmiddleware:\n  - model_call_limit:\n      max_model_calls: 300\n---\n\nBody."
        _write_project(tmp_path, agent_frontmatter={}, extra_agents={"bad": bad})

        manifest = compile_manifest(tmp_path, compile_selector="a")

        assert "a" in manifest.agents
        with pytest.raises(RecursionLimitConfigError, match="Agent 'bad'"):
            compile_manifest(tmp_path)


def test_build_warnings_are_held_back_only_while_the_stand_in_stack_is_built(caplog):
    import logging

    from abt.runtime.recursion_floor import _quiet_build_warnings

    log = logging.getLogger("abt.test_recursion_floor")
    with caplog.at_level("WARNING", logger=log.name):
        with _quiet_build_warnings():
            log.warning("inside")
            log.error("error inside is still reported")
        log.warning("outside")

    assert "inside" not in caplog.text.replace("error inside is still reported", "")
    assert "error inside is still reported" in caplog.text
    assert "outside" in caplog.text


def test_overlapping_quiet_holds_restore_logging_once_both_exit() -> None:
    """A second hold taken inside the first must not record the first's WARNING level as the one to restore."""
    import logging

    from abt.runtime.recursion_floor import _quiet_build_warnings

    assert logging.root.manager.disable == logging.NOTSET
    first, second = _quiet_build_warnings(), _quiet_build_warnings()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    second.__exit__(None, None, None)

    try:
        assert logging.root.manager.disable == logging.NOTSET
    finally:
        logging.disable(logging.NOTSET)
