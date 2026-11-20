"""LangGraph v2 ``astream`` chunk handling (isolated for testing and API churn)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import orjson
from pydantic import BaseModel, ConfigDict, field_validator

from abt.contracts.types import RunGuardrailSummary, RunStop
from abt.infra.debug_log import is_debug_log_enabled, log_debug_event, preview_text_for_log
from abt.infra.llm.constants import INVALID_TOOL_NAME_MARKER, START_SUBAGENT_TASK_TOOL
from abt.infra.llm.run_stop import stop_from_message
from abt.infra.redaction import redact_sensitive_values
from abt.infra.token_usage_format import tokens_in_out_phrase
from abt.log import get_logger

logger = get_logger(__name__)


def _tool_args_preview(args: dict) -> str:
    safe = redact_sensitive_values(args)
    try:
        body = orjson.dumps(safe, default=str).decode()
    except (TypeError, ValueError):
        body = str(safe)
    return preview_text_for_log(body)


class _StreamSink(Protocol):
    def tick(self) -> None: ...
    def append_supervisor_token(self, text: str) -> None: ...
    def append_progress_markdown(self, markdown: str) -> None: ...


@dataclass
class StreamRunState:
    """Mutable accumulator for one ``astream`` run (supervisor UX + token usage)."""

    tools_seen: list[str] = field(default_factory=list)
    seen_tool_names: set[str] = field(default_factory=set)
    #: Deep Agents ``task`` delegations (subagent names), distinct from ordinary tools.
    agents_seen: list[str] = field(default_factory=list)
    seen_agent_names: set[str] = field(default_factory=set)
    #: Skill slugs read during the run (detected from read_skill / read_file calls).
    skills_seen: list[str] = field(default_factory=list)
    seen_skill_names: set[str] = field(default_factory=set)
    total_in: int = 0
    total_out: int = 0
    had_text: bool = False
    text_parts: list[str] = field(default_factory=list)
    #: ``True`` when a LangGraph ``interrupt()`` was emitted — signals PAUSED_FOR_APPROVAL.
    has_interrupt: bool = False
    #: Non-empty when a budget-enforcement or loop-detection middleware injected a
    #: wrap-up message (detected via ``abt_run_warning`` in ``additional_kwargs``).
    #: Carries the actual marker value (``"budget_exhausted"`` or ``"loop_detected"``)
    #: so ``_drive_stream_once`` can forward it as ``run_warning``.
    middleware_warning: str = ""
    #: The typed record behind ``middleware_warning`` (detector, reason), read from the guard's closing message.
    middleware_stop: RunStop | None = None
    #: ``True`` when a supervisor model generation stopped at its output-token limit
    #: (see :func:`_generation_hit_output_limit`); surfaced as ``output_truncated``.
    output_truncated: bool = False
    #: Mutable guardrail accumulator during streaming; always instantiated.
    #: :class:`~abt.contracts.types.RunResult.guardrails` stays ``None`` until run end
    #: when a :class:`~abt.contracts.types.FrozenRunGuardrailSummary` snapshot is attached.
    guardrails: RunGuardrailSummary = field(default_factory=RunGuardrailSummary)
    #: Shared mutable dict threaded into the LangGraph ``configurable`` so
    #: ``TokenBudgetMiddleware`` can see subagent token usage via ``get_config()``.
    #: Key: ``"total"`` = combined (input + output) token delta from completed subagent runs.
    #: Populated by :func:`apply_stream_chunk` whenever a ``task`` tool call completes.
    _subagent_credits: dict[str, int] | None = field(default=None, repr=False)
    #: Token totals when each ``task`` tool call was dispatched (key = ``tool_call_id``).
    _pending_task_totals: dict[str, int] = field(default_factory=dict, repr=False)
    #: FIFO fallback when a ``task`` call has no ``id`` (rare; parallel calls without ids).
    _pending_task_fifo: list[int] = field(default_factory=list, repr=False)
    #: When set, LangGraph ``structured_response`` wins over streamed markdown for run text.
    structured_text: str = ""
    #: Serialized args from the last output-schema tool call (``ToolStrategy`` name match).
    schema_tool_call_text: str = ""
    #: Pydantic model ``__name__`` when the agent has ``output_schema`` (ToolStrategy tool name).
    output_schema_tool_name: str = ""


class FootnoteFieldConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    enabled: bool = True
    max_items: int | None = None

    @field_validator("max_items", mode="after")
    @classmethod
    def _validate_max_items(cls, v: int | None) -> int | None:
        if v is not None and v < 1:
            return None
        return v


class FootnoteConfig(BaseModel):
    model_config = ConfigDict(frozen=True)
    agents: FootnoteFieldConfig = FootnoteFieldConfig()
    skills: FootnoteFieldConfig = FootnoteFieldConfig()
    tools: FootnoteFieldConfig = FootnoteFieldConfig()
    tokens: FootnoteFieldConfig = FootnoteFieldConfig()

    @field_validator("agents", "skills", "tools", "tokens", mode="before")
    @classmethod
    def _coerce_bool_shorthand(cls, v: Any) -> Any:
        if isinstance(v, bool):
            return {"enabled": v}
        return v


_DEFAULT_FOOTNOTE_CONFIG = FootnoteConfig()


def _render_list(items: list[str], cfg: FootnoteFieldConfig) -> str | None:
    if not cfg.enabled or not items:
        return None
    if cfg.max_items is not None and len(items) > cfg.max_items:
        return " · ".join(items[: cfg.max_items]) + ", ..."
    return " · ".join(items)


def stream_footnote(
    tools_seen: list[str],
    agents_seen: list[str],
    skills_seen: list[str],
    total_in: int,
    total_out: int,
    *,
    config: FootnoteConfig | None = None,
) -> str:
    cfg = config or _DEFAULT_FOOTNOTE_CONFIG
    parts: list[str] = []
    rendered = _render_list(agents_seen, cfg.agents)
    if rendered:
        parts.append("Agents called: " + rendered)
    rendered = _render_list(skills_seen, cfg.skills)
    if rendered:
        parts.append("Skills used: " + rendered)
    rendered = _render_list(tools_seen, cfg.tools)
    if rendered:
        parts.append("Tools used: " + rendered)
    if cfg.tokens.enabled and (total_in > 0 or total_out > 0):
        parts.append(f"Tokens used: {tokens_in_out_phrase(total_in, total_out)}")
    return "\n".join(parts)


#: Content-block types that carry a model's reasoning, never text meant for a reader.
REASONING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking", "reasoning", "reasoning_content"})


def extract_text(content: Any, *, sep: str = "") -> str:
    """Extract plain text from an AIMessageChunk content field.

    Only text survives: bare strings and ``text`` blocks (a gateway may omit ``type``). Reasoning
    blocks (``thinking``, ``reasoning_content``) are dropped. *sep* joins the surviving blocks of a
    full response.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        # Provider-native structured output sometimes leaves JSON only here (no stream tokens).
        try:
            return orjson.dumps(content).decode("utf-8")
        except TypeError:
            return ""
    if isinstance(content, list):
        return sep.join(
            p if isinstance(p, str) else p["text"]
            for p in content
            if isinstance(p, str)
            or (isinstance(p, dict) and p.get("type") in (None, "text") and isinstance(p.get("text"), str))
        )
    return ""


def output_schema_tool_name_from_schema(schema: type[BaseModel] | None) -> str:
    """Return the LangChain ``ToolStrategy`` tool name for *schema*, or ``""``."""
    return schema.__name__ if schema is not None else ""


def finalize_stream_text(state: StreamRunState) -> tuple[str, str]:
    """Return ``(run_text, contract_fallback_text)`` for output-schema validation.

    Prefer ``structured_response`` and schema tool-call args over concatenated stream
    markdown so ``output_schema`` agents validate even when the model narrates in prose.
    """
    joined = "".join(state.text_parts)
    if state.structured_text:
        return state.structured_text, state.schema_tool_call_text or ""
    if state.schema_tool_call_text:
        return state.schema_tool_call_text, joined
    return joined, state.schema_tool_call_text or ""


def _pretty_json_for_stream(raw: str) -> str:
    """Best-effort indented rendering of a compact JSON payload for terminal display.

    Falls back to *raw* verbatim if it isn't valid JSON (e.g. a plain string result) —
    display-only, so it never touches the compact text used for contract validation.
    """
    try:
        return orjson.dumps(orjson.loads(raw), option=orjson.OPT_INDENT_2).decode("utf-8")
    except orjson.JSONDecodeError:
        return raw


def emit_final_structured_to_sink(sink: _StreamSink, state: StreamRunState) -> None:
    """Append the run's structured answer to the live stream, once, when the stream has ended.

    Structured output arrives whole, so there is nothing to gain from emitting it mid-stream. Doing
    so would print a draft that a rubric revision (``jump_to="model"``) can still reject, leaving the
    run working for minutes after the terminal showed an answer.
    """
    raw = state.structured_text or state.schema_tool_call_text
    if not raw:
        return
    sink.append_supervisor_token(_pretty_json_for_stream(raw))


def structured_response_to_stream_text(value: Any) -> str:
    """Serialize LangGraph agent ``structured_response`` state for run text + contract validation."""
    if isinstance(value, BaseModel):
        return value.model_dump_json()
    if isinstance(value, dict):
        try:
            return orjson.dumps(value, default=str).decode("utf-8")
        except TypeError:
            return str(value)
    if isinstance(value, str):
        return value
    try:
        return orjson.dumps(value, default=str).decode("utf-8")
    except TypeError:
        return str(value)


def tool_call_name_and_args(tc: object) -> tuple[str, dict]:
    """Normalize tool_call payloads that can be dicts or objects."""
    if isinstance(tc, dict):
        name = tc.get("name", "") or ""
        args = tc.get("args") or {}
    else:
        name = getattr(tc, "name", "") or ""
        args = getattr(tc, "args", None) or {}
    return name, args if isinstance(args, dict) else {}


_SKILL_PATH_PREFIXES = ("/.abt/skills/", "/.agents/skills/", "/external/", "/.remote/", "/.packages/")


def _extract_skill_name(tool_name: str, tool_args: dict) -> str | None:
    """Return skill slug if this tool call is reading a skill, else None."""
    if tool_name == "read_skill":
        return tool_args.get("skill_slug", "").strip() or None
    if tool_name == "read_file":
        # deepagents' read_file names the argument ``file_path``; ``path`` is kept for other file tools.
        path = str(tool_args.get("file_path") or tool_args.get("path") or "")
        if not path.endswith("/SKILL.md"):
            return None
        if not any(path.startswith(p) for p in _SKILL_PATH_PREFIXES):
            return None
        parts = path.strip("/").split("/")
        idx = len(parts) - 1
        if idx > 0:
            return parts[idx - 1]
    return None


def tool_call_id(tc: object) -> str:
    """Return LangChain tool-call id when present (pairs dispatch with ToolMessage)."""
    if isinstance(tc, dict):
        return str(tc.get("id") or "")
    return str(getattr(tc, "id", "") or "")


def _generation_hit_output_limit(message: Any) -> bool:
    """Return ``True`` when a model message stopped because it ran out of output tokens.

    Each provider names the stop reason differently: Bedrock Converse ``stopReason``,
    Anthropic ``stop_reason`` (``max_tokens``), OpenAI ``finish_reason`` (``length``).
    """
    metadata = getattr(message, "response_metadata", None) or {}
    return (
        metadata.get("stopReason") == "max_tokens"
        or metadata.get("stop_reason") == "max_tokens"
        or metadata.get("finish_reason") == "length"
    )


def chunk_namespace_is_subagent(ns: Any) -> bool:
    if not ns:
        return False
    return any(isinstance(s, str) and s.startswith("tools:") for s in ns)


_MIDDLEWARE_HOOK_NS = re.compile(r"\.(?:before|after)_(?:agent|model):")


def chunk_namespace_is_middleware(ns: Any) -> bool:
    """True for a chunk from an agent middleware's own inner graph (e.g. the rubric grader).

    LangGraph names such a namespace ``<Middleware>.<hook>:<id>``. Its ``model`` node is not a
    turn of the run: its tool calls (``GraderResponse``) and text are the middleware's, never
    the run's answer or narration.
    """
    return bool(ns) and any(isinstance(s, str) and _MIDDLEWARE_HOOK_NS.search(s) for s in ns)


def _is_invalid_tool_name_error(tool_msg: Any) -> bool:
    """True when this ToolMessage reports a tool call naming a tool that doesn't exist.

    Narrow on purpose: a tool that ran and *failed* also carries ``status="error"``, and it really
    was used — only a name that never resolved to a tool is filtered out of the footnote.

    Matched on ``INVALID_TOOL_NAME_MARKER``'s stable literal span rather than importing
    ``INVALID_TOOL_NAME_ERROR_TEMPLATE`` (``langgraph.prebuilt.tool_node``): it is a format
    string, so a substring check is what a match looks like either way. The span deliberately
    reaches past "is not a valid tool" into ", try one of [" — a real tool's own error text
    could plausibly contain the shorter phrase, and misreading that as "never existed" would
    drop a tool that genuinely ran from the footnote.
    """
    if getattr(tool_msg, "status", "") != "error":
        return False
    content = getattr(tool_msg, "content", "")
    return isinstance(content, str) and INVALID_TOOL_NAME_MARKER in content


def _pop_pending_task_snapshot(state: StreamRunState, tool_msg: Any) -> int | None:
    """Return the token snapshot taken when this ``task`` ToolMessage was dispatched."""
    tc_id = getattr(tool_msg, "tool_call_id", None) or ""
    if tc_id and tc_id in state._pending_task_totals:
        return state._pending_task_totals.pop(tc_id)
    if state._pending_task_fifo:
        return state._pending_task_fifo.pop(0)
    return None


def _apply_subagent_credit(state: StreamRunState, baseline: int) -> None:
    """Add stream-measured token delta since *baseline* into the shared credits dict."""
    if state._subagent_credits is None:
        return
    delta = (state.total_in + state.total_out) - baseline
    if delta > 0:
        state._subagent_credits["total"] += delta
        logger.debug(
            "[STREAM] Subagent token credit: +%d (running total=%d)",
            delta,
            state._subagent_credits["total"],
        )


def _credit_delegated_agent(state: StreamRunState, sub_name: object) -> None:
    # Model-supplied args are unvalidated here: a list or dict would raise on the set lookup and abort the stream.
    if isinstance(sub_name, str) and sub_name and sub_name not in state.seen_agent_names:
        state.seen_agent_names.add(sub_name)
        state.agents_seen.append(sub_name)


def flush_pending_subagent_credits(state: StreamRunState) -> None:
    """Credit in-flight subagent usage when the stream stops before ``task`` returns.

    Uses the earliest pending snapshot so parallel in-flight ``task`` calls are not
    double-counted on hard timeout (best-effort; normal completion still credits per task).
    """
    if state._subagent_credits is None:
        return
    if not state._pending_task_totals and not state._pending_task_fifo:
        return
    snapshots = list(state._pending_task_totals.values()) + list(state._pending_task_fifo)
    state._pending_task_totals.clear()
    state._pending_task_fifo.clear()
    if snapshots:
        _apply_subagent_credit(state, min(snapshots))


def apply_stream_chunk(chunk: dict, state: StreamRunState, sink: _StreamSink) -> None:
    """Update *state* and *sink* from one LangGraph v2 stream chunk."""
    ns = chunk.get("ns") or ()
    is_subagent = chunk_namespace_is_subagent(ns)
    # Only the run's own turns shape its answer text: a subagent's or a middleware's must not.
    is_own_turn = not is_subagent and not chunk_namespace_is_middleware(ns)

    chunk_type = chunk.get("type")
    if chunk_type is None:
        return

    match chunk_type:
        case "messages":
            data = chunk.get("data")
            if not isinstance(data, (list, tuple)) or len(data) != 2:
                return
            token, _metadata = data

            usage = getattr(token, "usage_metadata", None)
            if usage:
                state.total_in += usage.get("input_tokens", 0)
                state.total_out += usage.get("output_tokens", 0)
                logger.debug(
                    "[STREAM] token usage update (subagent=%s): +%s in, +%s out (total=%s in/%s out)",
                    is_subagent,
                    usage.get("input_tokens", 0),
                    usage.get("output_tokens", 0),
                    state.total_in,
                    state.total_out,
                )

            # Budget/loop markers from subagents must not override the supervisor run outcome.
            if not is_subagent and not state.middleware_warning:
                stop = stop_from_message(token)
                if stop is not None:
                    state.middleware_warning = stop.kind
                    state.middleware_stop = stop
                    logger.debug("[STREAM] middleware warning detected: %s", stop.kind)

            token_type = getattr(token, "type", "")
            # Checked per chunk, not only on the final one: the stop reason may arrive on
            # any chunk of the generation, and the flag is sticky once set.
            if is_own_turn and token_type.lower().startswith("ai") and _generation_hit_output_limit(token):
                state.output_truncated = True

            # Only the model's own output is answer text: not a tool result, nor a message a
            # middleware injected into the thread (e.g. the rubric's revision request).
            if is_own_turn and token_type.lower().startswith("ai"):
                text = extract_text(token.content)
                if text and not getattr(token, "tool_call_chunks", None):
                    state.had_text = True
                    state.text_parts.append(text)
                    sink.append_supervisor_token(text)

        case "updates":
            data = chunk.get("data")
            if not isinstance(data, dict):
                return
            for node_name, node_data in data.items():
                # LangGraph surfaces interrupt() calls as "__interrupt__" entries in updates.
                # Set the flag so the stream processor can emit run_warning="paused_for_approval".
                if node_name == "__interrupt__":
                    state.has_interrupt = True
                    continue

                # LangChain ``create_agent`` + ``response_format`` puts the parsed model in
                # ``structured_response`` on the ``"model"``/``"model_request"`` graph node; the
                # AIMessage ``content`` can be empty, so ``messages`` chunks alone yield no text.
                # Gated on both the node name and ``output_schema_tool_name`` (this run's own
                # declared output_schema): middleware such as ``RubricMiddleware`` runs an internal
                # grader sub-agent (its own ``response_format``) whose ``structured_response`` lands
                # on a differently-named node (e.g. ``"RubricMiddleware.after_agent"``) in this same
                # non-``tools:`` namespace, and would otherwise be mistaken for the run's real answer
                # -- both when the run has no output_schema at all, and when it does but the grader's
                # node fires after the model's.
                if (
                    isinstance(node_data, dict)
                    and is_own_turn
                    and state.output_schema_tool_name
                    and node_name in ("model_request", "model")
                ):
                    sr = node_data.get("structured_response")
                    if sr is not None:
                        raw = structured_response_to_stream_text(sr)
                        if raw:
                            state.structured_text = raw
                            state.had_text = True

                msgs = node_data.get("messages", []) if isinstance(node_data, dict) else []

                if is_own_turn and isinstance(node_data, dict) and node_data.get("jump_to") == "model":
                    # A middleware sending the agent back to the model (the rubric's revision
                    # request) supersedes the draft streamed so far. Keyed on the jump, not on the
                    # injected message: a hook that appends a message after the final answer and
                    # lets the graph end leaves that answer standing.
                    state.text_parts.clear()
                    state.structured_text = ""
                    state.schema_tool_call_text = ""
                    state.had_text = False

                if is_own_turn and node_name in ("model_request", "model"):
                    for msg in msgs:
                        if getattr(msg, "tool_calls", None):
                            # This turn made a tool call, so the conversation continues --
                            # any text streamed before/alongside it (e.g. "Let me check the
                            # API first.") is narration for a non-final turn, not the run's
                            # real answer. Without this, that narration and a later, unrelated
                            # final turn's text get concatenated with no separator into a
                            # single ``RunResult.text``.
                            state.text_parts.clear()
                            # ``had_text`` must stay in sync with "is there persisted output
                            # text right now" -- callers (e.g. head_execution.py) use it to
                            # decide between an error/empty-response outcome and a real one.
                            # Only ``False`` when nothing else (an output-schema tool call
                            # already resolved earlier this same iteration, or a prior turn's
                            # ``structured_response``) still holds real content.
                            state.had_text = bool(state.structured_text or state.schema_tool_call_text)
                        for tc in getattr(msg, "tool_calls", []):
                            tc_name, tc_args = tool_call_name_and_args(tc)
                            skill_name = _extract_skill_name(tc_name, tc_args)
                            if skill_name and skill_name not in state.seen_skill_names:
                                state.seen_skill_names.add(skill_name)
                                state.skills_seen.append(skill_name)
                            if (
                                state.output_schema_tool_name
                                and tc_name == state.output_schema_tool_name
                                and tc_args is not None
                            ):
                                raw = structured_response_to_stream_text(tc_args)
                                if raw:
                                    # Kept even when the emit below is skipped:
                                    # ``finalize_stream_text`` falls back to these raw args when no
                                    # ``structured_response`` ever arrives.
                                    state.schema_tool_call_text = raw
                                    state.had_text = True
                            if tc_name == "task":
                                # Snapshot per tool_call_id so parallel task calls don't clobber each other.
                                snapshot = state.total_in + state.total_out
                                tc_id = tool_call_id(tc)
                                if tc_id:
                                    state._pending_task_totals[tc_id] = snapshot
                                else:
                                    state._pending_task_fifo.append(snapshot)
                                sub_name = tc_args.get("subagent_type", "")
                                if is_debug_log_enabled():
                                    log_debug_event(
                                        "[STREAM]",
                                        "task_tool",
                                        subagent_namespace=is_subagent,
                                        subagent_type=sub_name or "unknown",
                                        args_preview=_tool_args_preview(tc_args),
                                    )
                                logger.info(
                                    "[STREAM] Subagent delegation requested: subagent_type=%r",
                                    sub_name or "unknown",
                                )
                                label = f"_{sub_name.replace('-', ' ').title()}..._"
                                sink.append_progress_markdown(f"\n{label}\n")
                                _credit_delegated_agent(state, sub_name)
                            elif tc_name and is_debug_log_enabled():
                                log_debug_event(
                                    "[STREAM]",
                                    "tool_call",
                                    subagent_namespace=is_subagent,
                                    tool=tc_name,
                                    args_preview=_tool_args_preview(tc_args),
                                )
                            # Background delegations return before the subagent runs, so they take no token
                            # snapshot; only the delegate's name is credited.
                            if tc_name == START_SUBAGENT_TASK_TOOL:
                                _credit_delegated_agent(state, tc_args.get("subagent_type"))

                if node_name == "tools":
                    for msg in msgs:
                        name = getattr(msg, "name", "") or ""
                        if name:
                            logger.debug(
                                "[STREAM] Tool event: tool=%r (subagent=%s)",
                                name,
                                is_subagent,
                            )
                        if name == "task" and not is_subagent:
                            pending = _pop_pending_task_snapshot(state, msg)
                            if pending is not None:
                                _apply_subagent_credit(state, pending)
                        elif name and _is_invalid_tool_name_error(msg):
                            # A hallucinated tool name (e.g. the ``$FUNCTION_NAME`` placeholder from
                            # a leaked tool-call prompt template) is not a tool that ran — keep it
                            # out of the "Tools used" footnote.
                            # WARNING, not DEBUG/INFO: a model calling a tool that doesn't exist is
                            # a prompt or tool-wiring problem worth seeing, not routine noise.
                            logger.warning("[STREAM] Model called a tool that does not exist: %r", name)
                        # Like ``task`` (never recorded as a tool), a background start is reported under
                        # "Agents called", not "Tools used".
                        elif name and name != START_SUBAGENT_TASK_TOOL and name not in state.seen_tool_names:
                            state.seen_tool_names.add(name)
                            state.tools_seen.append(name)

        case "custom":
            data = chunk.get("data")
            if isinstance(data, dict):
                st = data.get("status")
                if isinstance(st, str) and st.strip():
                    logger.debug(
                        "[STREAM] Custom status update (subagent=%s): %s",
                        is_subagent,
                        st.strip(),
                    )
                    sink.append_progress_markdown(f"\n_{st.strip()}_\n")

        case _:
            pass
