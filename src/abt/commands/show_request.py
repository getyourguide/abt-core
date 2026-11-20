"""``abt compile --show-request``: the model request an agent sends, assembled by the real runtime path.

The agent is built exactly as ``abt run`` builds it (``AgentBuildTool`` -> ``create_agent_from_config``) and
invoked once with a recording chat model that stops at the first model call. Everything the middleware stack
adds to the system prompt or the tool list is therefore visible, with no network access and no tokens spent.
"""

from __future__ import annotations

import functools
import json
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, SystemMessage
from langchain_core.outputs import ChatResult
from pydantic import Field

from abt.artifacts import WritableManifest
from abt.infra.token_estimator import estimate_tokens
from abt.log import get_logger

logger = get_logger(__name__)

#: Stands in for the user turn: the request shape does not depend on its content.
PLACEHOLDER_PROMPT = "<your prompt>"


class RequestCaptured(Exception):
    """Raised by the recording model once the first request is stored; ends the run before any I/O."""


class RecordingChatModel(BaseChatModel):
    """Chat model that stores the messages and tools it is asked to send, then stops the run.

    ``model_name`` and the reported provider mirror the real model: deepagents picks its model-specific
    harness profile from exactly those two values.
    """

    model_name: str = "recording"
    ls_provider: str = "recording"
    #: Shared by reference across every model the build creates; pydantic would copy a ``dict`` field.
    sink: Any = Field(default=None, exclude=True)

    @property
    def _llm_type(self) -> str:
        return "recording"

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"ls_provider": self.ls_provider, "ls_model_name": self.model_name, "ls_model_type": "chat"}

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        specs = [t if isinstance(t, dict) else convert_to_openai_tool(t) for t in tools]
        return self.bind(tools=specs, **kwargs)

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        if self.sink is not None and "messages" not in self.sink:
            self.sink["messages"] = list(messages)
            self.sink["tools"] = list(kwargs.get("tools") or [])
        raise RequestCaptured


@dataclass(frozen=True, slots=True)
class MiddlewareLine:
    name: str
    source: str


@dataclass(frozen=True, slots=True)
class ModelRequestPreview:
    agent: str
    model_id: str
    system_blocks: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    middleware: list[MiddlewareLine]
    stack: list[str] = field(default_factory=list)


def _text_of(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        text = block.get("text")
        return text if isinstance(text, str) else json.dumps(block, ensure_ascii=False, default=str)
    return str(block)


def _blocks(message: SystemMessage | None) -> list[dict[str, Any]]:
    if message is None:
        return []
    content = message.content
    parts = content if isinstance(content, list) else [content]
    return [
        {"index": i, "tokens": estimate_tokens(_text_of(part)), "text": _text_of(part)} for i, part in enumerate(parts)
    ]


def _tool_entry(spec: dict[str, Any]) -> dict[str, Any]:
    fn = spec.get("function") if isinstance(spec.get("function"), dict) else spec
    name = str(fn.get("name") or spec.get("type") or "?")
    return {"name": name, "tokens": estimate_tokens(json.dumps(spec, default=str)), "schema": spec}


def _message_entry(msg: BaseMessage) -> dict[str, Any]:
    content = msg.content
    text = content if isinstance(content, str) else "\n".join(_text_of(p) for p in content)
    return {"role": msg.type, "text": text, "tokens": estimate_tokens(text)}


def _middleware_lines(
    config: Any, manifest: WritableManifest, agent_name: str, project_root: Path
) -> list[MiddlewareLine]:
    """Declared middleware with the layer each entry came from."""
    from abt.artifacts import resource_to_node
    from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations_with_sources

    node = resource_to_node(manifest.agents[agent_name], project_root)
    _, sources = _resolve_middleware_declarations_with_sources(node, manifest.project_config.for_agent(agent_name))
    return [
        MiddlewareLine(name, sources.get(name, "default"))
        for name in (next(iter(e)) for e in config.middleware_declarations)
    ]


@dataclass(frozen=True)
class _Tap:
    sink: dict[str, Any]
    agent_name: str


#: Which preview, if any, the current asyncio task is building. A ContextVar (not a module global) keeps a
#: concurrent preview or a real run in the same process from being routed through the recording model.
_ACTIVE_TAP: ContextVar[_Tap | None] = ContextVar("abt_show_request_tap", default=None)


def _recording_model(sink: dict[str, Any], model_id: str | None = None, **kwargs: Any) -> RecordingChatModel:
    from abt.runtime.base import get_model as real_get_model
    from abt.runtime.middleware_builder import _profile_default_model_id

    spec = model_id or _profile_default_model_id() or "recording"
    try:
        real = real_get_model(model_id, **kwargs)
    except Exception as exc:
        logger.debug("show-request: real model for %r unavailable (%s); using the model id prefix", spec, exc)
        provider, _, name = spec.partition(":")
        return RecordingChatModel(model_name=name or provider, ls_provider=provider, sink=sink)
    from deepagents._models import get_model_identifier, get_model_provider

    return RecordingChatModel(
        model_name=get_model_identifier(real) or spec,
        ls_provider=get_model_provider(real) or "recording",
        profile=getattr(real, "profile", None),
        sink=sink,
    )


def _route_get_model(real: Any) -> Any:
    def _get_model(*args: Any, **kwargs: Any) -> Any:
        tap = _ACTIVE_TAP.get()
        return real(*args, **kwargs) if tap is None else _recording_model(tap.sink, *args, **kwargs)

    return _get_model


def _route_create_agent(real: Any) -> Any:
    def _create(*args: Any, **kwargs: Any) -> Any:
        tap = _ACTIVE_TAP.get()
        if tap is not None and kwargs.get("name") in (tap.agent_name, f"{tap.agent_name}-supervisor"):
            tap.sink["stack"] = [type(m).__name__ for m in kwargs.get("middleware") or ()]
        return real(*args, **kwargs)

    return _create


@functools.cache
def _install_taps() -> None:
    """Wrap the build path's model and agent factories once; each wrapper is a passthrough outside a preview.

    The wrappers are the only seam: ``get_model`` is bound by name in two modules and ``create_agent`` in two
    more (abt's and deepagents'), and neither is injectable through ``AgentBuildTool``.
    """
    import deepagents.graph as deepagents_graph

    import abt.runtime.agent_factory as agent_factory
    import abt.runtime.middleware_builder as middleware_builder

    agent_factory.get_model = _route_get_model(agent_factory.get_model)
    middleware_builder.get_model = _route_get_model(middleware_builder.get_model)
    agent_factory.lc_create_agent = _route_create_agent(agent_factory.lc_create_agent)
    deepagents_graph.create_agent = _route_create_agent(deepagents_graph.create_agent)


@contextmanager
def _recording_build(sink: dict[str, Any], agent_name: str) -> Iterator[None]:
    """Route every ``get_model`` call of this task's build (agent, subagents, middleware) to a recording model.

    Also records the final middleware list handed to LangChain's ``create_agent`` for *agent_name*: deepagents
    and abt both add middleware that is declared nowhere, and this is the one place the whole stack is visible.
    """
    _install_taps()
    token = _ACTIVE_TAP.set(_Tap(sink, agent_name))
    try:
        yield
    finally:
        _ACTIVE_TAP.reset(token)


def _link_materialized_skills(scratch_run_results: Path, project_run_results: Path) -> None:
    """Expose the project's fetched ``github(...)`` skills to the preview's scratch workspace.

    Remote skills resolve to ``<workspace>/target/skills`` and the workspace is derived from the run-results
    path, so a scratch workspace would otherwise see none of them and the request would omit the skill listing.
    """
    from abt.infra.io.workspace import workspace_dir_from_run_results_dir

    materialized = workspace_dir_from_run_results_dir(project_run_results) / "target" / "skills"
    if materialized.is_dir():
        scratch_skills = workspace_dir_from_run_results_dir(scratch_run_results) / "target" / "skills"
        scratch_skills.symlink_to(materialized, target_is_directory=True)


async def build_model_request(
    manifest: WritableManifest,
    agent_name: str,
    *,
    project_root: Path,
    prompt: str = PLACEHOLDER_PROMPT,
) -> ModelRequestPreview:
    """Assemble *agent_name*'s first model request through the runtime's own build path."""
    from abt import AgentBuildTool
    from abt.infra.llm.prompt_builder import build_messages
    from abt.runtime.agent_factory import create_agent_from_config
    from abt.runtime.middleware_builder import _profile_default_model_id

    tool = AgentBuildTool(project_root, manifest=manifest)
    sink: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="abt-show-request-") as tmp:
        run_results = Path(tmp) / "target" / "run_results" / "show-request"
        run_results.mkdir(parents=True)
        _link_materialized_skills(run_results, tool.context.run_results_dir)
        # Subagents are built (and their models resolved) while the config resolves, so the recorder covers both.
        with _recording_build(sink, agent_name):
            config = await tool.get_config(agent_name, run_results_dir=run_results)
            agent = create_agent_from_config(config, run_results_dir=run_results)
            messages = build_messages(prompt, None, few_shots=config.few_shots)
            try:
                await agent.ainvoke({"messages": messages}, {"configurable": {"thread_id": "show-request"}})
            except RequestCaptured:
                pass
    if "messages" not in sink:
        raise RuntimeError(f"Agent {agent_name!r} finished without calling the model; no request to show.")
    sent: list[BaseMessage] = sink["messages"]
    system = next((m for m in sent if isinstance(m, SystemMessage)), None)
    used = _middleware_lines(config, manifest, agent_name, project_root)
    return ModelRequestPreview(
        agent=agent_name,
        model_id=config.model_id or _profile_default_model_id() or "(profile default)",
        system_blocks=_blocks(system),
        tools=[_tool_entry(t) for t in sink["tools"]],
        messages=[_message_entry(m) for m in sent if not isinstance(m, SystemMessage)],
        middleware=used,
        stack=sink.get("stack", []),
    )


def render_model_request(preview: ModelRequestPreview) -> str:
    """Plain-text rendering: a token summary first, then each part exactly as sent."""
    sys_tokens = sum(b["tokens"] for b in preview.system_blocks)
    tool_tokens = sum(t["tokens"] for t in preview.tools)
    msg_tokens = sum(m["tokens"] for m in preview.messages)
    out = [
        f"Model request for agent '{preview.agent}' (model: {preview.model_id})",
        f"~{sys_tokens + tool_tokens + msg_tokens} tokens: system {sys_tokens} "
        f"({len(preview.system_blocks)} block(s)), tools {tool_tokens} ({len(preview.tools)}), messages {msg_tokens}",
        "",
        "== Middleware (declared) ==",
    ]
    out += [f"  {m.name:<24} {m.source}" for m in preview.middleware] or ["  (none)"]
    if preview.stack:
        out += ["", "== Runtime middleware stack (outermost first) ==", "  " + ", ".join(preview.stack)]
    for b in preview.system_blocks:
        out += ["", f"== System block {b['index']} (~{b['tokens']} tokens) ==", b["text"]]
    out += ["", "== Tools =="]
    out += [f"  {t['name']:<28} ~{t['tokens']} tokens" for t in preview.tools] or ["  (none)"]
    for t in preview.tools:
        out += ["", f"-- {t['name']} --", json.dumps(t["schema"], indent=2, ensure_ascii=False, default=str)]
    for m in preview.messages:
        out += ["", f"== {m['role']} message (~{m['tokens']} tokens) ==", m["text"]]
    return "\n".join(out)
