"""Source legibility for `abt chat`: table rendering, mock/live toggles, $EDITOR round-trip."""

from __future__ import annotations

import click
import yaml

from abt.commands.chat.state import ChatSession
from abt.commands.dispatch_flags import parse_mock_sources_dict, validate_mock_sources_for_agent
from abt.workflows.schema import PlainEdge


def _node_source_owners(session: ChatSession) -> dict[str, str]:
    """source_name -> the downstream agent node it feeds.

    A source is a workflow node now (not an agent-own ``sources:`` ref) — it has no
    branching of its own, so it only ever appears as the ``from`` side of a plain edge
    into the agent that consumes it (see ``abt.workflows.resolve_workflow_node_kinds``). A
    bare-agent session (no declared workflow) has no workflow graph, so no source nodes.
    """
    manifest = session.manifest
    known_sources = getattr(manifest, "sources", {}) or {}
    workflows = getattr(manifest, "workflows", {}) or {}
    workflow = workflows.get(session.workflow)
    owners: dict[str, str] = {}
    if workflow is None:
        return owners
    for edge in workflow.edges:
        if isinstance(edge, PlainEdge) and edge.source in known_sources:
            owners.setdefault(edge.source, edge.target)
    return owners


def known_source_names(session: ChatSession) -> set[str]:
    return set(_node_source_owners(session))


def unpinned_source_names(session: ChatSession) -> list[str]:
    """Sorted source names still available as a target for typed input.

    Pinned names (``--mock-source``) are settled for the session, so they drop out of the
    rotation entirely -- that is what makes the count below a count of *choices the user
    still has*, rather than of sources the workflow happens to declare.
    """
    return sorted(known_source_names(session) - session.pinned)


def resolve_typed_input(session: ChatSession, line: str) -> tuple[str | None, str]:
    """Where a typed line goes: ``(source_name, text)``, or ``(None, text)`` for the prompt.

    The whole `abt chat` interaction model, in one decision keyed on how many sources are
    still unpinned:

    * **none** -- there is nowhere for text to go but the prompt. Covers a sourceless
      workflow and a workflow whose every source is pinned; both are the same situation,
      not two rules.
    * **one** -- the line IS that source's payload, taken verbatim. Deliberately no
      ``<name>:`` parsing here: a real Slack/Jira payload routinely contains a colon
      ("note: deploy is broken") and splitting it would silently truncate the user's text
      to serve a disambiguation nobody needs when there is only one target.
    * **two or more** -- ``<name>: value``. Genuinely ambiguous otherwise, and guessing a
      target would be worse than asking, so an unprefixed or unknown name raises.

    Raises ``ValueError`` (caught and printed by the REPL, which then survives) rather than
    returning an error sentinel -- callers in session.py already funnel every command/turn
    failure through one printed line.
    """
    unpinned = unpinned_source_names(session)
    if not unpinned:
        return None, line
    if len(unpinned) == 1:
        return unpinned[0], line

    name, sep, value = line.partition(":")
    name = name.strip()
    if not sep or name not in unpinned:
        raise ValueError(f"name the source — `<name>: value`. Available: {', '.join(unpinned)}")
    return name, value.strip()


def source_table(session: ChatSession) -> list[tuple[str, str, str, str]]:
    """(source_name, owning_node, 'mocked'|'live', preview) rows, one per source in the
    workflow's node union. preview is '<empty>' or '<N chars>' -- never the raw payload."""
    rows = []
    for name, node in _node_source_owners(session).items():
        state = "live" if name in session.live else "mocked"
        payload = session.mocks.get(name, "")
        preview = "<empty>" if not payload else f"<{len(payload)} chars>"
        rows.append((name, node, state, preview))
    return rows


def set_mock(session: ChatSession, name: str, value: str) -> None:
    """Raises ValueError via validate_mock_sources_for_agent if name is unknown."""
    validate_mock_sources_for_agent({name: value}, agent_source_names=known_source_names(session))
    session.mocks[name] = value
    session.live.discard(name)


def set_live(session: ChatSession, name: str) -> None:
    validate_mock_sources_for_agent({name: ""}, agent_source_names=known_source_names(session))
    session.live.add(name)
    session.mocks.pop(name, None)


def edit_mocks_via_editor(session: ChatSession) -> str:
    """Opens $EDITOR on a YAML doc of every known source (comment header + current
    mocks), applies valid results, returns a human-readable summary line.

    Raises RuntimeError when $EDITOR is unset OR the edit was aborted without saving
    (click.edit() returns None in both cases -- they're indistinguishable at this layer);
    session.py's slash-command error boundary catches this and prints it, so the REPL
    itself never crashes and previous mocks are left untouched (nothing was mutated before
    the raise). Invalid YAML or a non-mapping document, in contrast, is NOT an exception --
    it keeps previous mocks and returns a message saying so directly, since a save DID
    happen and silently discarding it would be more surprising than reporting it inline."""
    known = _node_source_owners(session)
    header = (
        f"# abt chat - {session.workflow} - edit payloads, save to apply\n"
        "# copy this block into --mock-sources for CI\n"
    )
    body = yaml.safe_dump({name: session.mocks.get(name, "") for name in known}, sort_keys=False)
    edited = click.edit(header + body)
    if edited is None:
        raise RuntimeError("$EDITOR is unset or the edit was aborted. Use `/source mock <name> <value>` instead.")
    try:
        parsed = yaml.safe_load(edited) or {}
    except yaml.YAMLError as exc:
        return f"parse error: {exc}. Keeping previous mocks."
    if not isinstance(parsed, dict):
        return "parse error: edited document must be a mapping of source name to payload. Keeping previous mocks."
    try:
        clean = parse_mock_sources_dict(parsed)
        validate_mock_sources_for_agent(clean, agent_source_names=set(known))
    except ValueError as exc:
        return f"parse error: {exc}. Keeping previous mocks."
    for name, value in clean.items():
        session.mocks[name] = value
        session.live.discard(name)
    if not clean:
        return "0 sources updated"
    sizes = ", ".join(f"{n} ({len(v)} chars)" for n, v in clean.items())
    return f"{len(clean)} sources updated - {sizes}"
