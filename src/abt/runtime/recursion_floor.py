"""``recursion_limit`` floor for ``model_call_limit.max_model_calls``, checked by ``abt compile``.

Every ``before_model``/``after_model`` hook of an agent's middleware compiles to its own LangGraph
node, so one model round-trip costs more graph steps than one. A ``recursion_limit`` below
``max_model_calls`` round-trips lets LangGraph's ``GraphRecursionError`` end the run before ``max_model_calls``
can. The cost depends only on the resolved middleware stack, so compile assembles that stack from the
manifest (no model client, no tools loaded) and counts the nodes with LangChain's own rules — a bad
pairing fails ``abt compile`` instead of every dispatch.
"""

from __future__ import annotations

import logging
import math
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware

from abt.context.namespace import EnvVarError
from abt.exceptions import DOCS_BASE_URL, RecursionLimitConfigError
from abt.infra.llm.token_budget_middleware import AbtModelCallLimitMiddleware
from abt.log import get_logger
from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations, resolve_agent_config
from abt.runtime.agent_build.budget_resolver import delegation_recursion_explicit, resolve_agent_budgets
from abt.runtime.agent_build.types import AgentRole
from abt.runtime.effective_config import resolve_subagent_recursion_limit, resolve_top_level_agent_recursion_limit

if TYPE_CHECKING:
    from abt.artifacts.models import WritableManifest
    from abt.project import ProjectConfig
    from abt.runtime.agent_node import AgentNode
    from abt.runtime.config import AgentConfig

logger = get_logger(__name__)

__all__ = ["charged_recursion_limit", "check_manifest_recursion_floors", "round_trip_node_count"]

#: Extra headroom for one-time graph steps (entry node, final response) beyond the
#: steady-state per-round-trip cost.
_RECURSION_LIMIT_MARGIN = 10


def _overrides(mw: Any, *hooks: str) -> bool:
    return any(getattr(type(mw), hook) is not getattr(AgentMiddleware, hook) for hook in hooks)


def _framework_owned(mw: Any) -> bool:
    return bool(getattr(type(mw), "framework_owned", False))


def round_trip_node_count(
    middleware: list[Any], *, has_tools: bool, deepagents_skills: bool = False, framework: bool = False
) -> int:
    """LangGraph nodes visited per model round-trip of an agent built with *middleware*.

    Mirrors ``langchain.agents.factory``: the ``model`` node, one node per ``before_model``/
    ``after_model`` hook (sync or async), and a ``tools`` node when the agent has tools, a
    middleware contributes one, or a middleware wraps tool calls. ``before_agent``/
    ``after_agent`` nodes run once per invocation, not per round-trip.

    The hooks of framework-owned middleware (every agent has them, nobody declared them) are left out
    unless *framework* is set: ``recursion_limit`` is the budget of the stack the project configured, and
    :func:`charged_recursion_limit` makes up for the rest at run time.

    *deepagents_skills*: a supervisor with ``skills:`` also gets deepagents' own ``SkillsMiddleware``,
    which is not in *middleware* (``create_deep_agent`` adds it) and has a ``before_model`` hook.
    """
    hooked = [m for m in middleware if framework or not _framework_owned(m)]
    hooks = sum(
        _overrides(m, "before_model", "abefore_model") + _overrides(m, "after_model", "aafter_model") for m in hooked
    )
    tools_node = (
        has_tools
        or any(getattr(m, "tools", None) for m in middleware)
        or any(_overrides(m, "wrap_tool_call", "awrap_tool_call") for m in middleware)
    )
    return 1 + int(tools_node) + hooks + int(deepagents_skills)


def charged_recursion_limit(
    limit: int, middleware: list[Any], *, has_tools: bool, deepagents_skills: bool = False
) -> int:
    """*limit* widened by the share of each round-trip that framework-owned hooks take.

    A configured ``recursion_limit`` of ``max_model_calls * nodes + margin`` keeps meaning "``max_model_calls``
    round-trips of the stack I declared", whatever the framework adds to every agent.
    """
    configured = round_trip_node_count(middleware, has_tools=has_tools, deepagents_skills=deepagents_skills)
    actual = round_trip_node_count(middleware, has_tools=has_tools, deepagents_skills=deepagents_skills, framework=True)
    return math.ceil(limit * actual / configured)


def _clientless_model() -> Any:
    """Stand-in model for assembling a stack at compile time, when no credentials may exist.

    Its profile claims native structured output (so no ``output_schema`` guard hook is counted when
    the real model might not need one) and a context window (so a fractional ``compaction``
    trigger resolves) — a floor that is too low is a missed error, one too high a false one.
    """
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    return FakeListChatModel(responses=[""], profile={"max_input_tokens": 200_000, "structured_output": True})


def _stub_tool() -> Any:
    from langchain_core.tools import tool

    @tool
    def stub() -> str:
        """Stands in for the agent's real tools, which compile does not load."""
        return ""

    return stub


_quiet_lock = threading.Lock()
_quiet_depth = 0
_quiet_previous = logging.NOTSET


@contextmanager
def _quiet_build_warnings() -> Iterator[None]:
    """Hold back warnings while a stand-in stack is built.

    They describe the real build (e.g. ``tool_retry`` dropped for an agent with approvals) and would
    repeat on every compile, once per delegation edge, naming a stub tool that is not the agent's.

    ``logging.disable`` is process-global, so overlapping holds (compiles on several threads) share one
    depth counter: only the outermost saves and restores the level. A hold that saved another's
    ``WARNING`` as the level to restore would leave logging disabled for the rest of the process.
    """
    global _quiet_depth, _quiet_previous
    with _quiet_lock:
        if _quiet_depth == 0:
            _quiet_previous = logging.root.manager.disable
            logging.disable(logging.WARNING)
        _quiet_depth += 1
    try:
        yield
    finally:
        with _quiet_lock:
            _quiet_depth -= 1
            if _quiet_depth == 0:
                logging.disable(_quiet_previous)


def _assemble_stack(
    node: AgentNode,
    *,
    role: AgentRole,
    recursion_limit: int,
    project_root: Path,
    project_config: ProjectConfig,
    effective_tools: list[Any],
    supervisor: bool,
    delegation_overrides: dict[str, Any] | None,
) -> list[Any] | None:
    """The agent's final middleware list, or ``None`` when it has no ``max_model_calls`` to check."""
    from abt.runtime.agent_factory import _assemble_middleware

    # Gate on the declared budget before building the config: that builds the agent's output contract,
    # and compile must not do that (nor assemble anything) for the agents that have no max_model_calls to check.
    declarations = _resolve_middleware_declarations(node, project_config)
    max_model_calls, _ = resolve_agent_budgets(
        role=role, middleware_declarations=declarations, delegation_overrides=delegation_overrides
    )
    if max_model_calls is None:
        return None
    config: AgentConfig = resolve_agent_config(
        node,
        role=role,
        system_prompt="",
        tools=effective_tools,
        few_shots=[],
        skills=[],
        skill_allowlist=None,
        recursion_limit=recursion_limit,
        project_root=project_root,
        project_config=project_config,
        project_confirmation=project_config.confirmation,
        project_tools=project_config.tools,
        project_general_purpose=project_config.general_purpose_subagent,
        project_tool_result_cache=project_config.tool_result_cache,
        delegation_overrides=delegation_overrides,
    )
    model = _clientless_model()
    with tempfile.TemporaryDirectory(prefix="abt-recursion-floor-") as tmp:
        return _assemble_middleware(
            config,
            supervisor=supervisor,
            run_results_dir=Path(tmp),
            workspace_routes=[],
            context_root=Path(tmp),
            effective_tools=effective_tools,
            interrupt_on_names=frozenset(config.tool_confirmations),
            background_subagents=[],
            model=model,
            model_factory=lambda *_a, **_k: model,
        )


def _check_agent(
    node: AgentNode,
    *,
    role: AgentRole,
    recursion_limit: int,
    project_root: Path,
    project_config: ProjectConfig,
    delegation_overrides: dict[str, Any] | None = None,
) -> None:
    """Raise :class:`RecursionLimitConfigError` when *node* built as *role* can't fit its ``max_model_calls``."""
    supervisor = bool(node.iter_activates_items())
    has_tools = bool(node.tools or node.skills)
    try:
        with _quiet_build_warnings():
            middleware = _assemble_stack(
                node,
                role=role,
                recursion_limit=recursion_limit,
                project_root=project_root,
                project_config=project_config,
                effective_tools=[_stub_tool()] if has_tools else [],
                supervisor=supervisor,
                delegation_overrides=delegation_overrides,
            )
    except EnvVarError:
        logger.info("[COMPILE] Not checking recursion_limit for %r: an env_var() is unset at compile time", node.name)
        return
    except Exception as exc:
        # The stack here is built from stand-ins, so a failure to build it says nothing about the config.
        logger.warning("[COMPILE] Could not check recursion_limit for %r: %s: %s", node.name, type(exc).__name__, exc)
        return
    if middleware is None:
        return

    run_limit = next(
        (m.run_limit for m in middleware if isinstance(m, AbtModelCallLimitMiddleware) and m.run_limit), None
    )
    if run_limit is None:
        return
    nodes_per_round_trip = round_trip_node_count(
        middleware, has_tools=has_tools or supervisor, deepagents_skills=supervisor and bool(node.skills)
    )
    minimum = run_limit * nodes_per_round_trip + _RECURSION_LIMIT_MARGIN
    if recursion_limit < minimum:
        raise RecursionLimitConfigError(
            f"Agent {node.name!r}: recursion_limit={recursion_limit} is too low for "
            f"model_call_limit.max_model_calls={run_limit}. Each model round-trip costs "
            f"{nodes_per_round_trip} LangGraph steps in this agent's middleware stack "
            f"(model + tools + one node per before_model/after_model hook), so "
            f"recursion_limit would be exhausted after ~{recursion_limit // nodes_per_round_trip} "
            f"model calls — before max_model_calls ever gets a chance to end the run gracefully. "
            f"Set recursion_limit >= {minimum}, or lower max_model_calls.",
            code="E_RECURSION_LIMIT_TOO_LOW",
            hint=f"See {DOCS_BASE_URL}guides/loop-detection/ for how recursion_limit relates to middleware node count.",
        )


def check_manifest_recursion_floors(manifest: WritableManifest, *, project_root: Path) -> None:
    """Check every agent *manifest* can build, in each role it can be built in.

    Any agent can be the entry of a run (``abt run -s NAME``, a workflow node, a trigger), so every one is
    checked against the top-level ``recursion_limit``. Each ``subagents:`` reference is also checked
    against the limit its target is built with (``default_subagent_recursion_limit`` or a per-reference
    ``recursion_limit``).

    Config comes from *manifest*, never from a manifest that is already active in the process. Agents
    are checked with the environment present at compile; one whose middleware config reads an
    ``env_var()`` unset here, or whose stack can't be built from stand-ins, is skipped — compile only
    reports a pairing it can prove too low.
    """
    from abt.artifacts import resource_to_node

    nodes = {name: resource_to_node(res, project_root) for name, res in manifest.agents.items() if res.is_runnable}
    seen: set[tuple[str, tuple[tuple[str, Any], ...]]] = set()
    for name, node in nodes.items():
        project_config = manifest.project_config.for_agent(name)
        _check_agent(
            node,
            role="supervisor",
            recursion_limit=resolve_top_level_agent_recursion_limit(
                node=node, project_root=project_root, project_config=project_config
            ),
            project_root=project_root,
            project_config=project_config,
        )
        for dep_name, overrides in node.iter_activates_items():
            dep = nodes.get(dep_name)
            if dep is None or getattr(dep, "loom_remote", None) is not None:
                continue
            edge = (dep_name, tuple(sorted(overrides.items())))
            if edge in seen:
                continue
            seen.add(edge)
            dep_config = manifest.project_config.for_agent(dep_name)
            _check_agent(
                dep,
                role="delegation_subagent" if dep.iter_activates_items() else "leaf_subagent",
                recursion_limit=resolve_subagent_recursion_limit(
                    explicit_limit=delegation_recursion_explicit(dep, overrides),
                    project_root=project_root,
                    project_config=dep_config,
                    agent_name=dep_name,
                ),
                project_root=project_root,
                project_config=dep_config,
                delegation_overrides=overrides,
            )
