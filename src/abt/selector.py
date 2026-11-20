"""Agent/workflow selection.

A bare name selects that agent plus its full upstream delegation closure.

Supported CLI forms:

- ``agent`` — the agent plus its full upstream delegation closure.
- ``workflow:<name>`` — *compile selectors only* (see :data:`WORKFLOW_SELECTOR_PREFIX`): the
  union of that workflow's nodes' own upstream closures.

Strings starting with ``tag:`` are **not** valid for ``abt compile`` / ``abt test`` /
``abt run -s AGENT`` — use :func:`resolve_list_selector` / ``abt list -s tag:…``
instead. For dispatch use ``abt dispatch -s WORKFLOW``; ad-hoc post-run routing uses
``--expose type:value`` on ``abt dispatch``.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from abt.exceptions import AbtError
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.artifacts.models import WritableManifest
    from abt.workflows import WorkflowResource

logger = get_logger(__name__)


class UnknownAgentError(AbtError, ValueError):
    """An agent selector names no known agent: a usage error (exit 2).

    Also a :class:`ValueError` because the runner's workflow-redirect handlers catch that type.
    """


def _unknown_agent_error(subject: str, name: str, known: Iterable[str]) -> UnknownAgentError:
    """Build the error for *name*, suggesting the closest agent and listing the first few known ones."""
    known_names = sorted(known)
    max_to_show = 20
    if not known_names:
        known_msg = " No agents are defined."
    elif len(known_names) <= max_to_show:
        known_msg = " Known agents: " + ", ".join(known_names)
    else:
        displayed = ", ".join(known_names[:max_to_show])
        known_msg = f" Known agents (showing first {max_to_show} of {len(known_names)}): {displayed}"
    close = difflib.get_close_matches(name, known_names, n=1)
    hint = f" Did you mean {close[0]!r}?" if close else ""
    return UnknownAgentError(f"{subject}.{hint}{known_msg}", code="E_CLI_USAGE")


_TAG_SELECTOR_MSG = (
    "`tag:...` is not a valid `-s` value for compile/test. Use a plain agent name, or "
    "`abt list -s tag:<name>`. For agent runs use `abt run -s <agent>`; for dispatch use `abt dispatch -s <workflow>`."
)

_WORKFLOW_SELECTOR_MSG = (
    "`workflow:...` is not a valid agent selector — agent names can never contain ':'. It only "
    "selects a compile scope for `abt dispatch -s <workflow>` (or `abt chat <workflow>`). Use a "
    "plain agent name for `abt run`/`abt test`."
)


#: Explicit "this selector names a workflow, not an agent" sigil for *compile selectors*
#: (the ``compile_selector`` threaded into :mod:`abt.artifacts.compile_workflow.phase_selective`),
#: mirroring the existing ``tag:`` sigil on ``abt list -s``.
#:
#: Kind is never inferred from a bare string: names are unique only *within* each kind, so an
#: ``agents/foo.md`` and a ``workflows/foo.yaml`` can coexist. A bare ``foo`` compile selector is
#: therefore ALWAYS an agent selector (``abt run -s foo`` keeps running the agent) and only the
#: sigil form selects the workflow (``abt dispatch -s foo`` / ``abt chat foo`` thread
#: ``workflow:foo``). As a bonus the two strings hash to different partial-parse cache keys, so
#: the colliding name can't share one cached manifest across both commands.
WORKFLOW_SELECTOR_PREFIX = "workflow:"


def workflow_selector(name: str) -> str:
    """Build the explicit ``workflow:<name>`` compile selector for *name*."""
    return f"{WORKFLOW_SELECTOR_PREFIX}{name.strip()}"


def split_workflow_selector(raw_selector: str) -> str | None:
    """Return the workflow name of a ``workflow:<name>`` selector, or ``None`` if unprefixed.

    Raises :class:`ValueError` for a bare ``workflow:`` with nothing after the sigil (same
    shape as the ``tag:`` sigil's own empty-value error in :func:`resolve_list_selector`).
    """
    text = (raw_selector or "").strip()
    if not text.lower().startswith(WORKFLOW_SELECTOR_PREFIX):
        return None
    name = text[len(WORKFLOW_SELECTOR_PREFIX) :].strip()
    if not name:
        raise ValueError("workflow: selector requires a non-empty workflow name after 'workflow:'")
    return name


@dataclass(frozen=True)
class SelectedAgent:
    """Single agent to run — always plus its full upstream delegation closure."""

    name: str


def select_from_discovery(
    *,
    agent_tags: dict[str, list[str]],
    raw_selector: str,
) -> SelectedAgent:
    """Select an agent from a raw selector using agent name keys (pre-manifest).

    Same rules as :func:`select_from_manifest` but uses discovery-time tag map only to
    validate agent existence.
    """
    text = raw_selector.strip()
    if not text:
        raise ValueError("Selector must be non-empty")

    if text.startswith("tag:"):
        raise ValueError(_TAG_SELECTOR_MSG)
    if text.lower().startswith(WORKFLOW_SELECTOR_PREFIX):
        raise ValueError(_WORKFLOW_SELECTOR_MSG)
    name = text
    if name not in agent_tags:
        raise _unknown_agent_error(f"Unknown agent in selector '{raw_selector}': '{name}'", name, agent_tags)

    logger.info("Selected agent '%s' with its full run closure", name)
    return SelectedAgent(name=name)


def select_from_manifest(manifest: WritableManifest, raw_selector: str) -> SelectedAgent:
    """Select exactly one agent (plus its full upstream delegation closure)."""
    agent_tags = {n: list(ar.tags) for n, ar in manifest.agents.items()}
    return select_from_discovery(
        agent_tags=agent_tags,
        raw_selector=raw_selector,
    )


def resolve_selection(manifest: WritableManifest, name: str) -> SelectedAgent:
    """The ONE selection model for ``abt run -s <agent>``.

    No sigils, no ``--only``: *name* is a bare agent name and always runs
    its full subagent closure — there is no isolation mode left. Maps
    onto the same closure machinery ``select_from_manifest`` already uses — only the grammar
    differs.
    """
    text = (name or "").strip()
    if not text:
        raise ValueError("An agent name is required.")
    if text.lower().startswith(WORKFLOW_SELECTOR_PREFIX):
        raise ValueError(_WORKFLOW_SELECTOR_MSG)
    if text not in manifest.agents:
        # Defense in depth: the common case (a pure workflow name) is already redirected
        # before this ever compiles far enough to run (``_sync_prepare_run`` inspects
        # ``workflows/*.yaml`` up front) — this still fires for any caller that reaches
        # ``resolve_selection`` directly against an already-compiled manifest.
        if text in manifest.workflows:
            raise ValueError(
                f"{text!r} is a workflow, not an agent. `abt run` only accepts agent names — "
                f"use `abt dispatch -s {text}` to run it."
            )
        raise _unknown_agent_error(f"Unknown agent {text!r}", text, manifest.agents)

    logger.info("Selected agent '%s' with its full run closure", text)
    return SelectedAgent(name=text)


def resolve_workflow_selection(manifest: WritableManifest, name: str) -> WorkflowResource:
    """The ONE selection model for ``abt dispatch -s <workflow>`` — the workflow-only mirror of
    :func:`resolve_selection`. No sigils, no ``--only``: a workflow always runs its own
    declared topology exactly as authored in ``workflows/*.yaml``.

    Raises a redirect-shaped :class:`ValueError` when *name* is a known agent instead (pointing
    at ``abt run``) — matching design-reference.md, "Corrections from review": names are unique
    only *within* each kind, so a name can collide across kinds, and when it does, dispatch
    prefers the workflow (the more specific, intentional interpretation for this command).
    """
    text = (name or "").strip()
    if not text:
        raise ValueError("A workflow name is required.")
    workflow = manifest.workflows.get(text)
    if workflow is not None:
        return workflow
    if text in manifest.agents:
        raise ValueError(
            f"{text!r} is an agent, not a workflow. `abt dispatch` only accepts workflow names — "
            f"use `abt run -s {text}` to run it."
        )
    known_names = sorted(manifest.workflows)
    if not known_names:
        known_msg = " No workflows are defined."
    else:
        known_msg = " Known workflows: " + ", ".join(known_names)
    raise ValueError(f"Unknown workflow {text!r}.{known_msg}")


def parent_map_from_manifest(manifest: WritableManifest) -> dict[str, list[str]]:
    """``child -> [parents]`` for ``activates`` edges (same shape as selective compile)."""
    pm: dict[str, list[str]] = {n: [] for n in manifest.agents}
    for name, ar in manifest.agents.items():
        for dep in ar.activates:
            d = dep.name.strip()
            if d in manifest.agents:
                pm[name].append(d)
    return pm


def full_upstream_closure(root: str, parent_map: dict[str, list[str]]) -> frozenset[str]:
    """*root* plus every agent transitively reachable via ``activates`` parent edges."""
    seen: set[str] = {root}
    frontier: set[str] = {root}
    while frontier:
        nxt: set[str] = set()
        for n in frontier:
            for p in parent_map.get(n, []):
                if p not in seen:
                    seen.add(p)
                    nxt.add(p)
        frontier = nxt
    return frozenset(seen)


def resolve_list_selector(manifest: WritableManifest, raw_selector: str) -> frozenset[str]:
    """Resolve ``abt list -s`` to agent names (full manifest required).

    Supports only:

    - ``tag:<name>`` — every agent whose ``tags`` contains *name* (case-sensitive tag string).
    - ``name`` — that agent only.

    The ``+``/``N+`` upstream-depth grammar is deleted — a name is a bare
    filter, not a partial-closure browser.
    """
    text = raw_selector.strip()
    if not text:
        raise ValueError("List selector must be non-empty")

    if text.lower().startswith("tag:"):
        tag = text[4:].strip()
        if not tag:
            raise ValueError("tag: selector requires a non-empty tag after 'tag:'")
        names = frozenset(n for n, ar in manifest.agents.items() if tag in ar.tags)
        if not names:
            tags_all = sorted({t for ar in manifest.agents.values() for t in ar.tags})
            raise ValueError(f"No agents with tag {tag!r}. Known tags in project: {tags_all or '(none)'}")
        return names

    if text not in manifest.agents:
        raise _unknown_agent_error(f"Unknown agent in list selector {raw_selector!r}: {text!r}", text, manifest.agents)

    return frozenset({text})
