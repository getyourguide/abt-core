"""Build a LangGraph/Deep Agents runnable from a declarative :class:`AgentConfig`."""

from __future__ import annotations

import dataclasses
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import deepagents.middleware.filesystem as deepagents_filesystem
from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, create_deep_agent
from deepagents.backends import CompositeBackend
from deepagents.middleware._prompt_caching import append_prompt_caching_middleware as _append_prompt_caching_middleware
from deepagents.middleware.filesystem import FilesystemMiddleware, FsToolName
from deepagents.middleware.permissions import FilesystemPermission
from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents import create_agent as lc_create_agent
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.language_models import BaseChatModel

from abt.exceptions import DuplicateToolNameError, RuntimeExecutionError
from abt.infra.io.workspace import get_agent_run_dir, workspace_dir_from_run_results_dir
from abt.infra.llm.model_request_recorder import ModelRequestRecorder
from abt.infra.llm.structured_output_guard import StructuredOutputGuardMiddleware
from abt.infra.llm.subagent_stop_notice import SubagentStopNoticeMiddleware
from abt.infra.llm.tool_call_limit import ToolCallLimitMiddleware
from abt.infra.llm.tool_error_unwrap import build_tool_error_middleware
from abt.infra.llm.tool_message_repair import ToolMessageRepairMiddleware
from abt.infra.llm.tool_name_repair import ToolNameRepairMiddleware
from abt.infra.llm.tool_result_cache import ToolResultCacheMiddleware
from abt.infra.llm.write_todos_repair import WriteTodosRepairMiddleware
from abt.infra.stream_adapter import output_schema_tool_name_from_schema
from abt.log import get_logger
from abt.packages.workspace_routes import (
    WorkspaceRoute,
    collect_workspace_routes,
    resolve_filesystem_middleware,
)
from abt.runtime.agent_build.background_subagent import BackgroundSubagent
from abt.runtime.agent_build.background_subagent_middleware import (
    BackgroundSubagentMiddleware,
    compute_private_state_keys,
)
from abt.runtime.base import get_model, get_package_root, get_project_root
from abt.runtime.config import AgentConfig
from abt.runtime.effective_config import rekey_to_bound_tool_names
from abt.runtime.state import AbtAgentState
from abt.runtime.task_recursion_wrapper import TaskRecursionRecoveryMiddleware, wrap_subagents_for_recursion_capture
from abt.runtime.tool_runtime_middleware import ToolRuntimeCapMiddleware
from abt.runtime.tool_stubs import apply_tool_stubs
from abt.skills import (
    AbtSkillsMiddleware,
    normalize_skill_source_virtual,
    virtual_skill_path_to_disk,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from langchain_core.language_models import BaseChatModel

logger = get_logger(__name__)

__all__ = ["create_agent_from_config"]


#: Serialises :func:`_harness_overrides`: deepagents resolves the harness profile from its
#: process-global registry inside ``create_deep_agent`` and offers no per-call profile argument,
#: so the override is a scoped patch of that lookup. Builds are sync and short; the lock keeps two
#: threads from observing each other's override.
_HARNESS_LOCK = threading.Lock()


@contextmanager
def _harness_overrides(
    model: BaseChatModel, *, disable_general_purpose: bool, exclude_summarization: bool
) -> Generator[None, None, None]:
    """Scope deepagents harness-profile overrides to the ``create_deep_agent`` call they wrap.

    * *disable_general_purpose* — drop the auto-injected general-purpose subagent.
    * *exclude_summarization* — drop deepagents' own ``SummarizationMiddleware`` (main agent and
      GP subagent) when the agent declares abt's ``compaction``, so one summarizer owns history.

    Patches ``deepagents.graph._harness_profile_for_model`` (the one lookup ``create_deep_agent``
    makes for *model*) instead of re-registering under a provider key, so model-specific profiles
    keep every other field and the override can never leak past the call.
    """
    if not (disable_general_purpose or exclude_summarization):
        yield
        return
    import deepagents.graph as deepagents_graph

    with _HARNESS_LOCK:
        original = deepagents_graph._harness_profile_for_model

        def _overridden(resolved: Any, spec: str | None) -> HarnessProfile:
            profile = original(resolved, spec)
            if resolved is not model:
                return profile
            changes: dict[str, Any] = {}
            if disable_general_purpose:
                changes["general_purpose_subagent"] = GeneralPurposeSubagentProfile(enabled=False)
            if exclude_summarization:
                changes["excluded_middleware"] = profile.excluded_middleware | {"SummarizationMiddleware"}
            return dataclasses.replace(profile, **changes)

        deepagents_graph._harness_profile_for_model = _overridden
        try:
            yield
        finally:
            deepagents_graph._harness_profile_for_model = original


#: Routes that are read-only at runtime (skill discovery + pre-materialised context).
#: Turns the "read-only by convention" docstring claim in :func:`_backend` into
#: enforced behaviour via :class:`deepagents.middleware.permissions.FilesystemPermission`
#: (``deepagents>=0.5.2``).
_READ_ONLY_ROUTE_GLOBS: tuple[str, ...] = (
    "/.agents/**",
    "/external/**",
    "/.remote/**",
    "/workspace/context/**",
)


def _read_only_route_globs(extra_routes: list[WorkspaceRoute] | None = None) -> tuple[str, ...]:
    globs = list(_READ_ONLY_ROUTE_GLOBS)
    for wr in extra_routes or ():
        if wr.read_only:
            globs.append(f"{wr.virtual_prefix}**")
    return tuple(globs)


def _write_protected_globs(extra_routes: list[WorkspaceRoute] | None = None) -> tuple[str, ...]:
    return tuple(f"{wr.virtual_prefix}{glob}" for wr in extra_routes or () for glob in wr.write_protected)


def _default_supervisor_permissions(extra_routes: list[WorkspaceRoute] | None = None) -> list[FilesystemPermission]:
    """Deny writes to the read-only routes and to each route's write-protected paths; leave reads (and all
    writes elsewhere) alone.

    ``FilesystemPermission`` rules are first-match-wins and the default when no rule
    matches is *allow* — so a single deny rule is enough and existing writes to
    ``/workspace/`` (run results) and the ephemeral :class:`StateBackend` remain unchanged.
    """
    return [
        FilesystemPermission(
            operations=["write"],
            paths=[*_read_only_route_globs(extra_routes), *_write_protected_globs(extra_routes)],
            mode="deny",
        ),
    ]


#: Filesystem tools abt offers. deepagents' ``execute`` is left out because no abt backend can run commands
#: (the composite's default is ``StateBackend``). Leaving it registered would let a model that names it anyway
#: reach deepagents' "Execution not available" error, and deepagents also hides any tool named ``execute``
#: from the model, so a package tool with that name would be hidden too.
_FS_TOOLS_WITHOUT_EXECUTE: list[FsToolName] = ["ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep"]

# deepagents' read_file truncation notice tells the model to run `execute(command='jq ...')`. Read at call time from
# the module, so replacing it here covers every FilesystemMiddleware, including the ones deepagents builds itself.
deepagents_filesystem.READ_FILE_TRUNCATION_MSG = (
    "\n\n[Output was truncated due to size limits. "
    "The file content is very large. "
    "Use read_file with offset and limit to read it in parts, or grep to find the lines you need. "
    "Path: {file_path}]"
)


def _filesystem_override(
    config: AgentConfig, backend: CompositeBackend, permissions: list[FilesystemPermission], model: BaseChatModel
) -> list[FilesystemMiddleware]:
    """The ``FilesystemMiddleware`` that replaces deepagents' own on a supervisor and its general-purpose subagent.

    ``create_deep_agent`` builds its own ``FilesystemMiddleware`` with every tool and exposes no argument for
    ``offload_binary_content`` or the tool set; a middleware with the same ``.name`` is spliced over it. The
    replacement must be configured exactly as deepagents would: the permissions, and the model profile's tool
    descriptions (some built-in profiles rewrite ``read_file``).
    """
    import deepagents.graph as deepagents_graph

    profile = deepagents_graph._harness_profile_for_model(model, None)
    return [
        FilesystemMiddleware(
            backend=backend,
            custom_tool_descriptions=profile.tool_description_overrides,
            permissions=permissions,
            offload_binary_content=config.offload_binary_content,
            tools=list(_FS_TOOLS_WITHOUT_EXECUTE),
        )
    ]


#: Replaces deepagents' ~700-token skills boilerplate, whose worked example (a ``web-research`` skill for a
#: quantum-computing question) is unrelated to the project's skills. The three slots are required by ``SkillsMiddleware``.
_SKILLS_PROMPT = """## Skills

{skills_locations}{skills_load_warnings}

**Available Skills:**

{skills_list}

When a task matches a skill's description, read its SKILL.md with `read_file` (pass `limit=1000`: the default of \
100 lines is too small) before acting, and follow it. Skills may reference helper files; use the absolute paths \
from the list."""


def _skills_override(backend: CompositeBackend, skills: list[str] | None) -> list[SkillsMiddleware]:
    """The ``SkillsMiddleware`` that replaces deepagents' own on a supervisor and its general-purpose subagent.

    ``create_deep_agent`` builds its default with the long prompt and takes no argument to change it; a middleware
    with the same ``.name`` is spliced over it in place, keeping its position in the stack.
    """
    return [SkillsMiddleware(backend=backend, sources=skills, system_prompt=_SKILLS_PROMPT)] if skills else []


def _log_offload_binary_content(config: AgentConfig, *, gated: list[str]) -> None:
    if not config.offload_binary_content:
        return
    logger.info(
        "Agent %r: offload_binary_content on; binary read_file content goes to blobs/ in the run dir", config.name
    )
    if gated:
        # A run resumed after an approval gets a different ``/workspace``, so the media read before the pause is gone.
        logger.warning(
            "Agent %r: offload_binary_content is on and %s need approval; media read before an approval pause "
            "is unavailable to the model once the run resumes.",
            config.name,
            ", ".join(gated),
        )


def _backend(
    _rt: object,
    *,
    run_results_dir: Path,
    extra_routes: list[WorkspaceRoute] | None = None,
    context_root: Path | None = None,
    skill_allowmap: dict[str, frozenset[str]] | None = None,
) -> CompositeBackend:
    """Build a per-invocation CompositeBackend. Delegates to :func:`abt.runtime.agent_backend.build_agent_backend`."""
    from abt.runtime.agent_backend import build_agent_backend

    return build_agent_backend(
        run_results_dir, extra_routes=extra_routes, context_root=context_root, skill_allowmap=skill_allowmap
    )


def _structured_response_format(config: AgentConfig) -> Any:
    """Choose the structured-output strategy based on ``strict_tools``.

    * ``strict_tools: false`` (default) → ``ToolStrategy``.  The response
      schema becomes a forced tool call.  Tools are **not** bound with
      ``strict=True``, so providers skip constrained-decoding grammar
      compilation for tool inputs.  Works on every provider. Its
      ``handle_errors`` is :func:`~abt.infra.llm.structured_output_repair.minimal_structured_output_repair_message`
      rather than the LangChain default — on a missing-required-field failure (the common case:
      a model skips a field, not that it got the type wrong), the retry message names exactly
      which field(s) instead of a full raw exception dump plus generic "fix your mistakes"
      prose. Still retries every time; this only makes that turn cheaper, never skips it.
    * ``strict_tools: true`` → raw Pydantic class (``AutoStrategy``).
      LangChain picks the best native strategy and binds tools with
      ``strict=True``.  Can exceed grammar limits on Bedrock when
      many tools are present. Bypasses ``ToolStrategy`` (and so the repair message above)
      entirely — retry behavior on a validation failure is whatever ``AutoStrategy`` does
      natively. A model without native structured output (no ``structured_output`` in its
      profile) still ends up on ``ToolStrategy`` with LangChain's default ``handle_errors``.

    On every ``ToolStrategy`` path (all of ``strict_tools: false``, and the fallback above) a final turn in
    prose instead of the schema is handled by
    :class:`~abt.infra.llm.structured_output_guard.StructuredOutputGuardMiddleware`; see
    :func:`_can_end_in_prose` for when it is attached.
    """
    schema = config.output_schema
    if schema is None:
        return None
    if config.strict_tools:
        return schema
    from langchain.agents.structured_output import ToolStrategy

    from abt.infra.llm.structured_output_repair import minimal_structured_output_repair_message

    return ToolStrategy(schema, handle_errors=minimal_structured_output_repair_message)


def _native_structured_output(model: Any, *, has_tools: bool) -> bool:
    """Whether LangChain's ``AutoStrategy`` resolves to the provider's own structured output for *model*.

    Asks LangChain, not a copy of its rules: the answer depends on the model's profile, a name
    fallback list and a Gemini exception for agents with tools, all of which move between releases.
    ``has_tools`` stands in for the tool list, which LangChain only checks for being non-empty.
    """
    try:
        from langchain.agents.factory import _supports_provider_strategy
    except ImportError:
        # A guard that turns out inert costs one graph step; a missing one costs the run.
        logger.warning("Cannot ask LangChain whether %r has native structured output; assuming it has not", model)
        return False
    return _supports_provider_strategy(model, tools=[object()] if has_tools else None)


def _can_end_in_prose(config: AgentConfig, model: Any, *, has_tools: bool) -> bool:
    """Whether *config*'s final model turn can be plain text instead of the ``output_schema`` result.

    ``ToolStrategy`` makes the schema a tool call the model may skip, which is the default path and the
    ``AutoStrategy`` fallback of a model without native structured output. Native structured output
    (``ProviderStrategy``) parses the reply itself and raises on a bad one, so there is nothing to retry.
    """
    if config.output_schema is None:
        return False
    if not config.strict_tools:
        return True
    native = _native_structured_output(model, has_tools=has_tools)
    logger.debug(
        "agent %r: strict_tools on %s (profile structured_output=%r) -> %s structured output",
        config.name,
        getattr(model, "model_id", None) or getattr(model, "model_name", None) or type(model).__name__,
        (getattr(model, "profile", None) or {}).get("structured_output"),
        "native" if native else "tool-call",
    )
    return not native


def _vanilla_skill_roots(
    config: AgentConfig, *, run_results_dir: Path
) -> tuple[list[Path], dict[Path, frozenset[str]]]:
    """Disk roots for ``config.skills``, plus the allowed child dirs of roots narrowed to leaf picks."""
    roots: list[Path] = []
    allowed: dict[Path, frozenset[str]] = {}
    allowlist = {normalize_skill_source_virtual(k): v for k, v in (config.skill_allowlist or {}).items()}
    package_root = get_package_root()
    for raw in config.skills or []:
        virt = raw if str(raw).startswith("/") else f"/{raw}"
        disk = virtual_skill_path_to_disk(virt, package_root=package_root, run_results_dir=run_results_dir)
        if disk is not None and disk.is_dir():
            roots.append(disk)
            names = allowlist.get(normalize_skill_source_virtual(virt))
            if names is not None:
                allowed[disk] = names
    return roots, allowed


def _declares(config: AgentConfig, name: str) -> bool:
    """True if *config*'s resolved middleware declarations include *name*."""
    return any(name in entry for entry in config.middleware_declarations)


#: ``.name`` of every middleware ``create_deep_agent`` builds itself. A user middleware with one of
#: these names is spliced over deepagents' own instance (``_apply_custom_middleware``) instead of
#: being added — legitimate when intended, a silent loss of core behaviour when not.
_DEEPAGENTS_CORE_MIDDLEWARE_NAMES: frozenset[str] = frozenset(
    {
        "SkillsMiddleware",
        "FilesystemMiddleware",
        "SubAgentMiddleware",
        "SummarizationMiddleware",
        "PatchToolCallsMiddleware",
        "AsyncSubAgentMiddleware",
        "MemoryMiddleware",
        "AnthropicPromptCachingMiddleware",
    }
)


def _mw_name(mw: Any) -> str:
    return getattr(mw, "name", None) or type(mw).__name__


def _warn_deepagents_name_collisions(agent_name: str, declared: list[Any]) -> None:
    for mw in declared:
        if (name := _mw_name(mw)) in _DEEPAGENTS_CORE_MIDDLEWARE_NAMES:
            logger.warning(
                "Agent %r: middleware %r replaces deepagents' own %r on this supervisor "
                "(same .name). Rename it if it is meant to run in addition.",
                agent_name,
                type(mw).__name__,
                name,
            )


def _check_unique_middleware_names(agent_name: str, middleware: list[Any]) -> None:
    """Fail when two middleware share a ``.name`` — LangChain would reject one, deepagents would splice it."""
    seen: set[str] = set()
    dupes: set[str] = set()
    for name in map(_mw_name, middleware):
        (dupes if name in seen else seen).add(name)
    if dupes:
        raise RuntimeExecutionError(
            f"Agent {agent_name!r}: more than one middleware is named {', '.join(map(repr, sorted(dupes)))}. "
            "Each middleware in a stack needs a distinct `.name`; remove the duplicate declaration "
            "or give the project middleware its own name.",
            code="E_MIDDLEWARE_DUPLICATE",
        )


def _assemble_middleware(config: AgentConfig, **kwargs: Any) -> list[Any]:
    """The agent's final, ordered middleware list; see :func:`_assemble_stack`."""
    return _assemble_stack(config, **kwargs)[0]


def _assemble_stack(
    config: AgentConfig,
    *,
    supervisor: bool,
    run_results_dir: Path,
    workspace_routes: list[WorkspaceRoute],
    context_root: Path,
    effective_tools: list[Any],
    interrupt_on_names: frozenset[str],
    background_subagents: list[Any],
    model: Any,
    model_factory: Callable[..., Any] | None = None,
) -> tuple[list[Any], list[dict[str, str]]]:
    """Return the agent's final, ordered middleware list and its origins — the one owner of middleware order.

    *model_factory* replaces :func:`~abt.runtime.base.get_model` for the declared middleware that
    resolves its own model (e.g. ``compaction``); ``abt compile`` passes a clientless one.

    Order (first = outermost for ``wrap_tool_call``/``wrap_model_call``)::

        ToolErrorMiddleware              formats any exception escaping a tool call
        StructuredOutputGuard            when the agent can end in prose instead of its `output_schema` call
        <declared middleware>            abt.yaml -> entry agent -> frontmatter cascade
        HumanInTheLoop                   builtins tail, shared by leaf and supervisor
        SkillFilter
        skills + filesystem              leaf only (deepagents owns both on a supervisor)
        ToolMessageRepair
        BackgroundSubagent               supervisor with background subagents
        WriteTodosRepair                 when `todo_list` is declared
        ToolNameRepair
        ToolResultCache                  when config.tool_result_cache is set
        TaskRecursionRecovery            supervisor only
        ToolRuntimeCap                   innermost: its clock covers only the tool body
        prompt caching                   leaf only (deepagents appends its own)

    On a supervisor, ``create_deep_agent`` splices this list in after its own core stack.
    """
    from abt.runtime.middleware_builder import build_middleware_stack

    declared = build_middleware_stack(
        config,
        run_results_dir=run_results_dir,
        workspace_routes=workspace_routes,
        context_root=context_root,
        model_factory=model_factory,
    )
    if supervisor:
        _warn_deepagents_name_collisions(config.name, declared)

    tail: list[Any] = []
    if interrupt_on_names:
        from langchain.agents.middleware.human_in_the_loop import HumanInTheLoopMiddleware

        tail.append(HumanInTheLoopMiddleware(interrupt_on=_interrupt_on(interrupt_on_names)))
    if not supervisor:
        tail.extend(
            _leaf_skill_and_fs_middleware(
                config,
                run_results_dir=run_results_dir,
                workspace_routes=workspace_routes,
                context_root=context_root,
                effective_tools=effective_tools,
            )
        )
    tail.append(ToolMessageRepairMiddleware())
    if background_subagents:
        # `create_deep_agent` computes the same key set for its own SubAgentMiddleware from
        # `state_schema` + every attached middleware's `state_schema` — but only assigns it to
        # the middleware it built itself, so this one has to be told.
        tail.append(
            BackgroundSubagentMiddleware(
                background_subagents,
                private_state_keys=compute_private_state_keys(
                    state_schema=AbtAgentState, middleware=[*declared, *tail]
                ),
                timeout_seconds=config.subagent_timeout_seconds,
            )
        )

    # Tool-call wrappers. Each forces LangChain's create_agent to add a "tools" graph node even
    # for a tool-less agent, which inflates the per-round-trip node count that `abt compile` checks
    # recursion_limit against (recursion_floor.py) and can break a tight recursion_limit/model_call_limit
    # pairing — so they are attached only when the agent can actually call a tool (a supervisor always has `task`).
    tool_surface = [*effective_tools, *(t for mw in [*declared, *tail] for t in (getattr(mw, "tools", None) or []))]
    head: list[Any] = []
    if tool_surface or supervisor:
        head.append(build_tool_error_middleware())
        # write_todos only exists when the agent opts into the `todo_list` middleware
        # (deepagents>=0.7 does not wire TodoListMiddleware into create_deep_agent by default).
        if any(isinstance(m, TodoListMiddleware) for m in declared):
            tail.append(WriteTodosRepairMiddleware())
        tail.extend(
            _inner_tool_wrappers(
                config,
                tool_surface=tool_surface,
                protected_names=_repair_protected_names(interrupt_on_names, declared),
                supervisor=supervisor,
            )
        )
    # First in the list, so its after_model runs last: a token budget that ends the run does so before this asks for a retry.
    guard = (
        [StructuredOutputGuardMiddleware(tool_name=output_schema_tool_name_from_schema(config.output_schema))]
        if _can_end_in_prose(config, model, has_tools=bool(tool_surface) or supervisor)
        else []
    )
    middleware = [*head, *guard, *declared, *tail]
    if not supervisor:
        _append_prompt_caching_middleware(middleware)
    _check_unique_middleware_names(config.name, middleware)
    logger.debug("agent %r: middleware stack: %s", config.name, [_mw_name(m) for m in middleware])
    return middleware, _middleware_origins(middleware, declared=declared)


def _middleware_origins(middleware: list[Any], *, declared: list[Any]) -> list[dict[str, str]]:
    """Tag each middleware abt built ``"user"`` (declared in the agent file) or ``"framework"`` (added by abt).

    deepagents' own core middleware on a supervisor is not listed: only abt's list is known here, and
    naming deepagents' set from memory would report middleware that was never built for this agent.
    """
    declared_ids = {id(mw) for mw in declared}
    return [{"name": _mw_name(mw), "origin": "user" if id(mw) in declared_ids else "framework"} for mw in middleware]


def _interrupt_on(interrupt_on_names: frozenset[str]) -> dict[str, Any]:
    """HumanInTheLoop config for the confirmation-gated tools: approve or reject, nothing else.

    EditDecision/RespondDecision are deliberately not offered yet — no adapter surface
    (Slack modal, Jira custom field, TTY prompt) can render an "edit args" UI today.
    """
    from langchain.agents.middleware.human_in_the_loop import InterruptOnConfig

    return {name: InterruptOnConfig(allowed_decisions=["approve", "reject"]) for name in interrupt_on_names}


def _repair_protected_names(interrupt_on_names: frozenset[str], declared: list[Any]) -> frozenset[str]:
    """Tools name repair must never rewrite a call onto: confirmation-gated ones and call-limited ones.

    Read off the instances that enforce them, so the set is the names the limiter really counts.
    """
    limited = (name for mw in declared if isinstance(mw, ToolCallLimitMiddleware) for name in mw.limited_tool_names)
    return interrupt_on_names | frozenset(limited)


def _inner_tool_wrappers(
    config: AgentConfig, *, tool_surface: list[Any], protected_names: frozenset[str], supervisor: bool
) -> list[Any]:
    """abt's innermost ``wrap_tool_call`` wrappers, in order — fresh instances on every call.

    Shared by an agent's own stack and its general-purpose subagent's, so a tool runs under the
    same name repair, result cache and runtime caps whichever of the two calls it.
    """
    out: list[Any] = []
    if tool_surface:
        # Gated and call-limited tools (*protected_names*) are never repaired into: HumanInTheLoop and
        # ToolCallLimit act on the name the model emitted (see ToolNameRepairMiddleware).
        out.append(ToolNameRepairMiddleware(tool_surface, protected_names=protected_names))
    if config.tool_result_cache is not None:
        out.append(ToolResultCacheMiddleware(config.tool_result_cache))
    if supervisor:
        out.append(TaskRecursionRecoveryMiddleware())
    if config.tool_runtimes or config.graceful_timeout_seconds is not None:
        out.append(
            ToolRuntimeCapMiddleware(
                config.tool_runtimes,
                graceful_timeout_seconds=config.graceful_timeout_seconds,
                # A subagent is bounded by its own guardrails and the hard timeout; cutting it at the supervisor's
                # graceful deadline would discard work its own deadline allows. On a leaf, `task` is an ordinary tool.
                deadline_exempt_tools=frozenset({"task"}) if supervisor else frozenset(),
            )
        )
    return out


#: Declared middleware the supervisor's general-purpose subagent does not get. It runs everything else the
#: delegating agent declares (so a guardrail added later covers it by default): a declared subagent runs its own
#: declarations, and this one has none of its own.
_SUPERVISOR_ONLY_MIDDLEWARE: frozenset[str] = frozenset(
    {
        # Grades the delegating agent's final answer against its rubric; the subagent's report is not that answer.
        "rubric",
        # Adds `write_todos` and the `todos` state: the plan belongs to the delegating agent, and the repair for
        # that tool is wired by the supervisor's own assembly.
        "todo_list",
        # Adds the `eval` tool and its `tools.*` bridge: a change to the subagent's tool surface, not a guardrail.
        "code_interpreter",
    }
)


def _general_purpose_subagent(
    config: AgentConfig,
    *,
    run_results_dir: Path,
    workspace_routes: list[WorkspaceRoute],
    context_root: Path,
    effective_tools: list[Any],
    interrupt_on_names: frozenset[str],
    skills: list[str] | None,
    filesystem: list[FilesystemMiddleware],
    skills_middleware: list[SkillsMiddleware],
) -> dict[str, Any]:
    """The supervisor's ``general-purpose`` subagent, declared explicitly so it runs abt's stack.

    deepagents' auto-built one inherits only middleware whose ``.name`` matches one of its own
    default slots, so abt's tool-call wrappers (error formatting, result cache, runtime caps) and
    ``compaction`` would never reach it — yet it calls the supervisor's tools. Supplying the spec
    makes deepagents build it through its declarative-subagent path (same filesystem, summarizer,
    patch-tool-calls, skills and prompt caching as the default) with this middleware spliced in.

    The supervisor's declared middleware, minus :data:`_SUPERVISOR_ONLY_MIDDLEWARE`, gets its own fresh
    instances, built by the same :func:`build_middleware_stack` as the supervisor's: a subagent that calls
    the supervisor's tools must not be a way around the caps declared for them. deepagents' summarizer is
    excluded for it by the same harness override as for the supervisor, so each agent has one summarizer.
    Confirmation-gated tools stay gated: ``interrupt_on`` is passed through the spec.
    """
    from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT

    from abt.runtime.middleware_builder import build_middleware_stack

    # `output_schema` is dropped: the subagent ends in prose for its parent, so a budget or loop guard must not
    # synthesize the delegating agent's structured answer for it. `synthesis_model` stays, so a stopped subagent
    # still gets a model-written report.
    declared = build_middleware_stack(
        dataclasses.replace(config, output_schema=None),
        run_results_dir=run_results_dir,
        workspace_routes=workspace_routes,
        context_root=context_root,
        agent_name=f"{config.name}/{GENERAL_PURPOSE_SUBAGENT['name']}",
        only=frozenset(next(iter(entry)) for entry in config.middleware_declarations) - _SUPERVISOR_ONLY_MIDDLEWARE,
        subagent=True,
    )
    middleware = [
        build_tool_error_middleware(),
        SubagentStopNoticeMiddleware(),
        *declared,
        ToolMessageRepairMiddleware(),
        *_inner_tool_wrappers(
            config,
            tool_surface=effective_tools,
            protected_names=_repair_protected_names(interrupt_on_names, declared),
            supervisor=False,
        ),
        *filesystem,
        *skills_middleware,
    ]
    spec: dict[str, Any] = {**GENERAL_PURPOSE_SUBAGENT, "middleware": middleware}
    if skills:
        spec["skills"] = skills
    if interrupt_on_names:
        spec["interrupt_on"] = _interrupt_on(interrupt_on_names)
    return spec


def _leaf_skill_and_fs_middleware(
    config: AgentConfig,
    *,
    run_results_dir: Path,
    workspace_routes: list[WorkspaceRoute],
    context_root: Path,
    effective_tools: list[Any],
) -> list[Any]:
    """Skills + package-workspace filesystem middleware for a leaf agent."""
    out: list[Any] = []
    if config.skills:
        roots, allowed = _vanilla_skill_roots(config, run_results_dir=run_results_dir)
        if roots:
            out.append(AbtSkillsMiddleware(skill_roots=roots, allowed_skill_dirs=allowed))
    if not workspace_routes:
        return out
    mount_fs, surface_fs = resolve_filesystem_middleware(
        role="leaf_subagent",
        declared_tools=effective_tools,
        workspace_routes=workspace_routes,
        expose_fs_tools=config.expose_fs_tools,
    )
    if not mount_fs:
        return out
    fs_mw = FilesystemMiddleware(
        backend=_backend(
            None,
            run_results_dir=run_results_dir,
            extra_routes=workspace_routes,
            context_root=context_root,
            skill_allowmap=config.skill_allowlist,
        ),
        permissions=_default_supervisor_permissions(workspace_routes),
        offload_binary_content=config.offload_binary_content,
        tools=list(_FS_TOOLS_WITHOUT_EXECUTE),
    )
    if not surface_fs:
        fs_mw.tools = []
    out.append(fs_mw)
    logger.info(
        "Agent %r: filesystem middleware enabled for package workspace routes (%s, surface_fs_tools=%s)",
        config.name,
        ", ".join(wr.virtual_prefix for wr in workspace_routes),
        surface_fs,
    )
    return out


def _check_no_duplicate_tool_names(config: AgentConfig) -> None:
    """Fail fast when two or more of this agent's bound tools share one bare name.

    Independent MCP servers can each freely expose a tool called e.g. ``search_code`` —
    that's expected. But binding two same-named tools to *one* agent is ambiguous: the
    LLM's tool_calls only ever carry the bare name, so neither the model, the executor,
    nor any middleware that matches by bare name (``collapse``'s ``collapse_tools``) can
    tell them apart. Silently keeping both risks a wrong tool being called or two
    different tools' results being merged together.
    """
    by_name: dict[str, list[str]] = {}
    for t in config.tools or []:
        name = getattr(t, "name", None)
        if name:
            by_name.setdefault(name, []).append(getattr(t, "description", "") or "")
    duplicates = {name: descs for name, descs in by_name.items() if len(descs) > 1}
    if duplicates:

        def _describe(name: str, descs: list[str]) -> str:
            shown = "; ".join(d[:60] for d in descs if d)
            return f"{name!r} ({len(descs)}x{': ' + shown if shown else ''})"

        detail = "; ".join(_describe(name, descs) for name, descs in sorted(duplicates.items()))
        raise DuplicateToolNameError(
            f"Agent {config.name!r}: {len(duplicates)} tool name(s) are bound more than once: "
            f"{detail}. Two different MCP servers (or a local tool and an MCP tool) expose a "
            f"tool with the same bare name — tool_calls only carry that bare name, so abt "
            f"cannot tell them apart. Remove one of the colliding tool selections, or rename "
            f"the MCP tool via your MCP server's own configuration if it supports that.",
            code="E_DUPLICATE_TOOL_NAME",
        )


def _resolve_tool_confirmations(tool_confirmations: dict[str, Any], effective_tools: list[Any]) -> dict[str, Any]:
    """Re-key *tool_confirmations* from frontmatter spec names to bound tool names.

    ``config.tool_confirmations`` is keyed by the ``"source__tool"`` spec string from
    an agent's ``approvals:`` frontmatter (e.g. ``"gh__pr_create"``), but MCP-loaded
    tools keep the bare server-reported name (``"pr_create"``) — the name the model
    actually emits in ``tool_call["name"]`` and what ``HumanInTheLoopMiddleware``
    matches against. Left as-is, every gated MCP tool call misses the middleware's
    name lookup and silently auto-approves. Local (non-MCP) tools are
    registered under their spec name already, so those pass through unchanged.
    """
    return rekey_to_bound_tool_names(
        tool_confirmations, (name for t in effective_tools if (name := getattr(t, "name", None)))
    )


def _bind_subagent_checkpointer(subagents: list[Any], checkpointer: Any) -> list[Any]:
    """Rebind *checkpointer* onto each direct subagent's compiled graph.

    Subagent graphs are compiled in ``delegation_graph.py`` before a checkpointer
    exists (config-build is decoupled from checkpoint-backend resolution), so every
    ``CompiledSubAgent["runnable"]`` comes back with ``checkpointer=None``. deepagents'
    ``task``/``atask`` tool then invokes that graph directly via ``.ainvoke()`` rather
    than wiring it in as a LangGraph subgraph node, so it never picks up the parent's
    checkpointer through LangGraph's normal subgraph-inheritance path — any
    ``interrupt_on`` tool on that subagent raises an uncaught ``GraphInterrupt``
    instead of pausing. Setting ``.checkpointer`` directly is the same field
    LangGraph itself reads at invoke time (``self.checkpointer``), so this only fills
    in what compile-time wiring would have set had the checkpointer existed yet.

    Only binds one level deep: a subagent that itself delegates to further subagents
    would need the same treatment applied when *it* was built, which needs the
    checkpointer threaded into ``build_delegation_entry`` — not needed by any current
    workflow (single-level delegation only), so left for whoever hits it.
    """
    if checkpointer is None:
        return subagents
    for sub in subagents:
        if not isinstance(sub, dict):
            continue
        runnable = sub.get("runnable")
        if runnable is not None and hasattr(runnable, "checkpointer"):
            runnable.checkpointer = checkpointer
    return subagents


def create_agent_from_config(
    config: AgentConfig,
    *,
    run_results_dir: Path | None = None,
    checkpointer: Any = None,
) -> Any:
    """Build a LangGraph agent runnable from a declarative config.

    When ``config.recursion_limit`` is set (resolved in ``runtime/agent_build`` for manifest
    agents), it is bound via ``with_config``. Callers that build :class:`AgentConfig` manually
    should set ``recursion_limit`` if they need a non-default LangGraph budget.
    """
    _check_no_duplicate_tool_names(config)
    resolved_run_results_dir = run_results_dir or get_agent_run_dir()
    workspace_dir = workspace_dir_from_run_results_dir(resolved_run_results_dir)
    workspace_routes = collect_workspace_routes(get_project_root(), workspace_dir)

    # Snapshot compile artifacts into per-run isolation directory.
    # After this point, reconcile/recompile cannot affect this run.
    # NOTE: the AgentConfig (system_prompt, tools, middleware) is already
    # frozen in-memory from the manifest — only filesystem-served artifacts
    # (context, skills, repos) need snapshot protection.
    from abt.runtime.agent_backend import skill_source_routes, snapshot_context_for_run

    context_snapshot = snapshot_context_for_run(resolved_run_results_dir)

    from abt.runtime.middleware_builder import _profile_default_model_id

    n_sub = len(config.subagents)
    origin_tag = f" [EXTERNAL: {config.origin}]" if config.origin != "local" else ""
    logger.info(
        "Creating agent '%s' (model=%s, subagents=%d, run_results=%s)%s",
        config.name,
        config.model_id or _profile_default_model_id() or "default",
        n_sub,
        resolved_run_results_dir,
        origin_tag,
    )

    def _with_recursion_limit(agent: Any, middleware: list[Any], *, has_tools: bool) -> Any:
        if config.recursion_limit is None:
            return agent
        try:
            lim = int(config.recursion_limit)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"Invalid recursion_limit for agent {config.name!r}: "
                f"{config.recursion_limit!r} ({type(config.recursion_limit).__name__}); "
                "expected an int-compatible value."
            ) from exc
        from abt.runtime.recursion_floor import charged_recursion_limit

        lim = max(
            1,
            charged_recursion_limit(
                lim, middleware, has_tools=has_tools, deepagents_skills=bool(config.subagents and config.skills)
            ),
        )
        bind = getattr(agent, "with_config", None)
        if bind is not None:
            return bind({"recursion_limit": lim})
        logger.warning(
            "Agent %r has no with_config; recursion_limit=%s will not be bound on the runnable",
            config.name,
            lim,
        )
        return agent

    effective_tools = apply_tool_stubs(list(config.tools or []))

    # Confirmation gating: HumanInTheLoopMiddleware is attached (in _assemble_middleware)
    # whenever any tool has a ConfirmationPolicy, unconditionally — which gate (Slack, Jira,
    # CLI TTY, serve-API SSE, bypass) resolves the resulting interrupt is a run-time
    # decision made where the interrupt is resolved, not a build-time attach/skip decision
    # (see abt.infra.approvals.resolve_interactive).
    resolved_tool_confirmations = _resolve_tool_confirmations(config.tool_confirmations, effective_tools)
    interrupt_on_names = frozenset(resolved_tool_confirmations)
    _log_offload_binary_content(config, gated=sorted(interrupt_on_names))
    supervisor = bool(config.subagents)
    sync_subagents = [s for s in config.subagents if not isinstance(s, BackgroundSubagent)]
    # BackgroundSubagentMiddleware invokes these compiled graphs directly too (same
    # GraphInterrupt-on-None-checkpointer failure mode as sync_subagents) — same
    # CompiledSubAgent dict shape as sync_subagents, so the same binder applies.
    background_subagents = _bind_subagent_checkpointer(
        [s.compiled for s in config.subagents if isinstance(s, BackgroundSubagent)], checkpointer
    )
    model = get_model(config.model_id, extra_model_kwargs=config.model_kwargs or None)
    middleware, origins = _assemble_stack(
        config,
        supervisor=supervisor,
        run_results_dir=resolved_run_results_dir,
        workspace_routes=workspace_routes,
        context_root=context_snapshot,
        effective_tools=effective_tools,
        interrupt_on_names=interrupt_on_names,
        background_subagents=background_subagents,
        model=model,
    )
    # A callback on the model sees the request exactly as the provider gets it, whatever middleware
    # (abt's or deepagents') shaped it, so the recording never depends on middleware order.
    if isinstance(model, BaseChatModel):
        model.callbacks = [*(model.callbacks or []), ModelRequestRecorder(agent_name=config.name, middleware=origins)]

    def _finalize(agent: Any) -> Any:
        # ``with_config`` on a compiled LangGraph graph returns a COPY (unlike
        # a generic Runnable's delegating RunnableBinding), so this metadata
        # must be stamped on the object actually returned, after recursion
        # limit binding — not on the pre-``with_config`` instance.
        final_agent = _with_recursion_limit(agent, middleware, has_tools=bool(effective_tools) or supervisor)
        final_agent._abt_interrupt_on_names = interrupt_on_names
        final_agent._abt_tool_confirmations = resolved_tool_confirmations
        final_agent._abt_agent_name = config.name
        return final_agent

    if not supervisor:
        return _finalize(
            lc_create_agent(
                # Without a name the compiled graph is called "LangGraph", which is what
                # tracing backends (Braintrust/LangSmith) label the root span — every
                # leaf agent shows up as an indistinguishable "LangGraph" trace. The
                # supervisor branch below already names itself via create_deep_agent.
                name=config.name,
                model=model,
                tools=effective_tools,
                system_prompt=config.system_prompt,
                middleware=middleware,
                checkpointer=checkpointer,
                response_format=_structured_response_format(config),
                state_schema=AbtAgentState,
            )
        )

    # Delegation: Deep Agents supervisor when subagents are present
    skills = config.skills or None
    supervisor_routes = [
        *workspace_routes,
        *skill_source_routes(config.skills, run_results_dir=resolved_run_results_dir, extra_routes=workspace_routes),
    ]
    subagents = wrap_subagents_for_recursion_capture(_bind_subagent_checkpointer(sync_subagents, checkpointer))
    backend_instance = _backend(
        None,
        run_results_dir=resolved_run_results_dir,
        extra_routes=supervisor_routes,
        context_root=context_snapshot,
        skill_allowmap=config.skill_allowlist,
    )
    permissions = _default_supervisor_permissions(supervisor_routes)
    if config.general_purpose_enabled is not False and not any(
        isinstance(s, dict) and s.get("name") == "general-purpose" for s in subagents
    ):
        subagents.insert(
            0,
            _general_purpose_subagent(
                config,
                run_results_dir=resolved_run_results_dir,
                workspace_routes=workspace_routes,
                context_root=context_snapshot,
                effective_tools=effective_tools,
                interrupt_on_names=interrupt_on_names,
                skills=skills,
                filesystem=_filesystem_override(config, backend_instance, permissions, model),
                skills_middleware=_skills_override(backend_instance, skills),
            ),
        )
    with _harness_overrides(
        model,
        disable_general_purpose=config.general_purpose_enabled is False,
        exclude_summarization=_declares(config, "compaction"),
    ):
        agent = create_deep_agent(
            name=f"{config.name}-supervisor",
            model=model,
            system_prompt=config.system_prompt,
            tools=effective_tools,
            subagents=subagents,
            skills=skills,
            backend=backend_instance,
            checkpointer=checkpointer,
            middleware=[
                *middleware,
                *_filesystem_override(config, backend_instance, permissions, model),
                *_skills_override(backend_instance, skills),
            ],
            permissions=permissions,
            response_format=_structured_response_format(config),
            state_schema=AbtAgentState,
        )
    return _finalize(agent)
