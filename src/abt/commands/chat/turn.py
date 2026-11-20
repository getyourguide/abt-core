"""One `abt chat` turn: dispatch the workflow with the session's mocks, render node lines."""

from __future__ import annotations

from typing import cast

from abt.commands.chat.sources import known_source_names
from abt.commands.chat.state import ChatSession
from abt.commands.dispatch_run.coordinator import run_manifest_workflow
from abt.contracts.types import RunResult
from abt.output.sink import create_default_run_output_sink


def _mock_sources_for_turn(session: ChatSession) -> dict[str, str]:
    """Every known source name -> its mock payload, EXCEPT the ones opted live.

    This is the whole "sources start mocked" safety guarantee (plan Global Constraint #1),
    and it lives here because of how ``mock_sources`` is consumed downstream: the workflow
    source-node fetcher (``abt.commands.dispatch_run.compose_phase.build_source_node_fetcher``)
    fetches a source FOR REAL whenever its name is *absent* from the dict. Passing
    ``dict(session.mocks)`` therefore meant an
    untouched session (empty mocks) fetched EVERY source live on the very first turn --
    real, authenticated Jira/Slack/HTTP calls -- while ``/source list`` cheerfully printed
    "mocked" for all of them. Absence means live, so a name must be *present* (with an empty
    payload by default) to be mocked, and ``session.live`` is the only thing that removes it.
    """
    return {name: session.mocks.get(name, "") for name in known_source_names(session) if name not in session.live}


async def run_turn(session: ChatSession, text: str, *, source_name: str | None = None) -> RunResult:
    """Dispatch one turn for *text* -- as the workflow's prompt override, or as *source_name*'s payload.

    Exposures are always skipped (chat is a debug REPL, never a place to fire real
    side effects) and the checkpoint backend/thread are pinned to the session's own
    ``checkpoint_backend``/``thread_id`` (single source of truth set once in chat.py --
    ``memory`` when ``--ephemeral``, else ``--checkpoint-backend`` or ``sqlite``) so every
    turn resumes the same conversation and the REPL banner can never drift from what a
    turn actually dispatches against. Exceptions from the workflow dispatch propagate to
    the caller.
    """
    session.last_input = (source_name, text)
    if source_name is None:
        prompt_override: str | None = text
    else:
        # The typed line IS the source payload. It goes into session.mocks (so it persists
        # to later turns the user does not re-type it) and prompt_override stays None, which
        # leaves the workflow's OWN compiled prompt in place — the source node's mocked
        # payload flows through as this turn's `mock_sources` (build_source_node_fetcher),
        # then render_upstream_refs substitutes it into the composed user message, exactly
        # as it does in production. That substitution is also why checkpointing works:
        # two turns with different payloads are two distinct user messages on one thread.
        #
        # Deliberately mutating session.mocks/session.live/last_input HERE, before the
        # dispatch below that can raise: a transient workflow failure (a flaky retriever, a
        # timeout) should not discard the payload the user just typed -- /rerun (and the next
        # bare Enter) must still see it. The less obvious half of that same choice:
        # `session.live.discard(source_name)` flips a previously-live source back to mocked
        # even for a turn that never actually ran (the dispatch below throws), because the
        # decision to treat this text as source_name's new payload was already made the
        # moment resolve_typed_input routed the line here -- it does not depend on the turn
        # succeeding.
        session.mocks[source_name] = text
        session.live.discard(source_name)
        prompt_override = None
    mock_sources = _mock_sources_for_turn(session)
    result = await run_manifest_workflow(
        session.workflow,
        manifest=session.manifest,
        project_root=session.project_root,
        merged_template_vars={},
        providers_dir=None,
        skip_sources=False,
        context_file=None,
        target=session.target,
        profiles_dir=session.profiles_dir,
        workspace=session.workspace,
        final_response=False,
        show_llm_output=False,
        # final_response=True here (not the same flag passed to run_manifest_workflow above,
        # which controls prompt resolution, not sink choice) selects a silent ConsoleOutputSink
        # instead of a live-progress RichProgressSink -- on a real TTY, Rich's Live rendering
        # fights with the REPL's plain input()-based prompt, corrupting the terminal (checkmark
        # lines interleaving with/overwriting "> ", the cursor left in the wrong place after a
        # turn). session.py's _print_turn already owns 100% of a turn's output; this sink must
        # print nothing at all so it never duplicates or garbles that.
        output_sink=create_default_run_output_sink(final_response=True, show_llm_output=False),
        skip_exposures=True,
        mock_sources=mock_sources,
        prompt_override=prompt_override,
        checkpoint_backend=session.checkpoint_backend,
        checkpoint_thread_id=session.thread_id,
    )
    # @_with_run_lifecycle is untyped, so the decorated function reads as Any here.
    return cast(RunResult, result)


def _ordered_nodes(result: RunResult) -> list[RunResult]:
    """Flatten result's dep_results tree, upstream-first, ending with result itself, deduped.

    Real ``dep_results`` shapes are hybrid, not a clean single-parent tree: the workflow
    executor's ``_finalize`` (``abt.core.orchestrator.workflow_executor``) sets the terminal
    node's ``dep_results`` to the FULL flat list of every upstream node it ran (already
    oldest-first), while each of those upstream nodes' OWN ``dep_results`` still carries
    whatever immediate predecessor(s) it had when IT ran -- the exact same ``RunResult``
    object, not a copy. A naive recursive walk therefore visits shared upstream nodes more
    than once (verified live: a 3-node ``triage -> escalate -> close-ticket`` chain has
    ``close_ticket.dep_results == (triage, escalate)`` while ``escalate.dep_results ==
    (triage,)`` -- the identical ``triage`` object reachable both directly and via
    ``escalate``). Dedup by ``run_id`` -- the stable per-execution identity field the
    ``RunResult`` docstring calls out for exactly this (distinct from ``id()``, since
    ``dataclasses.replace()`` routinely mints a new object for the same logical execution)
    -- keeping the first occurrence, which is always the more-upstream position. Hand-built
    ``RunResult``s (e.g. in tests) commonly leave ``run_id`` at its default ``""``; treat
    every such node as unique via an ``id()`` fallback rather than collapsing them together.
    """
    seen: set[object] = set()
    ordered: list[RunResult] = []

    def visit(node: RunResult) -> None:
        key: object = node.run_id or id(node)
        if key in seen:
            return
        seen.add(key)
        for dep in node.dep_results:
            visit(dep)
        ordered.append(node)

    visit(result)
    return ordered


def render_node_lines(result: RunResult) -> list[str]:
    """Walk result.dep_results (upstream-first) then result itself; one
    '<agent_name> ▸ <first structured field>=<value>' line per node that has
    output, oldest-executed first. Empty structured -> no line for that node."""
    lines: list[str] = []
    for node in _ordered_nodes(result):
        if not isinstance(node.structured, dict) or not node.structured:
            continue
        first_key = next(iter(node.structured), None)
        if first_key is None:
            continue
        lines.append(f"{node.agent_name:<9} ▸ {first_key}={node.structured[first_key]}")
    return lines
