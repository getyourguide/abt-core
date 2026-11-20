"""Shared upstream-context helpers: render an agent's output as text and as an
``<upstream_agent>`` context block.

Used by the workflow executor (:mod:`abt.core.orchestrator.workflow_executor`) to render a node's
predecessors' outputs. :func:`_dep_output_text` and :func:`_upstream_block_for_result` are the
shared renderers; :func:`xml_escape_text` escapes attribute values.
"""

from __future__ import annotations

from collections.abc import Iterable
from xml.sax.saxutils import escape as _xml_escape

import orjson

from abt.contracts.types import RunStop
from abt.core.components.types import RunResult
from abt.infra.tool_call_artifacts import strip_leaked_tool_call_artifacts
from abt.log import get_logger


def xml_escape_text(value: str) -> str:
    return _xml_escape(value, {'"': "&quot;", "'": "&apos;"})


def xml_escape_body(value: str) -> str:
    """Escape text for an XML *text node* (unlike :func:`xml_escape_text`, which also
    escapes quotes for use inside an attribute value). Quote-escaping a text node is
    unnecessary and, for JSON-shaped bodies, corrupts every embedded string literal.

    Entity-escaping alone is injection-safety plumbing, not content hygiene: it stops a leaked
    tag from being parsed as real markup, but it preserves the artifact forever in an uglier,
    entity-encoded form rather than removing it (``</invoke>`` -> ``&lt;/invoke&gt;``, which
    then propagates hop to hop unchanged). See :func:`_dep_output_text`, which strips known
    artifacts *before* this function ever sees them.
    """
    return _xml_escape(value)


logger = get_logger(__name__)


def _sanitize_structured_value(value: object, *, field_names: tuple[str, ...]) -> object:
    """Recursively rebuild ``value`` with leaked artifacts stripped from every string leaf.

    Returns a NEW structure — never mutates ``value`` in place. ``dep_result.structured`` is
    the agent's canonical output (a workflow's conditional edges, contract validation, and
    ``run_results.json`` all read it verbatim); only the rendered *text* used for the next
    agent's ``thread_context`` should ever be sanitized, not the structured object itself.

    ``field_names`` accumulates down the tree: a nested dict's own keys are added to (not
    replacing) its ancestors' field names, so a leak matching either an outer or an inner
    field's name is caught.
    """
    if isinstance(value, str):
        return strip_leaked_tool_call_artifacts(value, field_names=field_names)
    if isinstance(value, dict):
        names = field_names + tuple(str(k) for k in value)
        return {k: _sanitize_structured_value(v, field_names=names) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_structured_value(v, field_names=field_names) for v in value]
    return value


def _dep_output_text(dep_result: RunResult) -> str:
    """Extract a dep's output as text: ``structured`` serialized to JSON if present, else raw
    ``.text``. Shared by upstream-block rendering, debug previews, and the ``upstream()``
    retriever-template token — all three want the same "what did this agent produce" value.

    The single choke point every one of those consumers goes through — leaked-artifact
    stripping (:func:`strip_leaked_tool_call_artifacts`) happens exactly once, here, rather
    than redundantly at every downstream hop.
    """
    if dep_result.structured is not None:
        try:
            sanitized = _sanitize_structured_value(dep_result.structured, field_names=())
            text = orjson.dumps(
                sanitized,
                option=orjson.OPT_INDENT_2 | orjson.OPT_NON_STR_KEYS,
                default=str,
            ).decode()
        except (TypeError, ValueError, RecursionError):
            text = strip_leaked_tool_call_artifacts(dep_result.text or "")
    else:
        text = strip_leaked_tool_call_artifacts(dep_result.text or "")
    return text


def _upstream_block_for_result(dep_name: str, dep_result: RunResult) -> str:
    safe_name = xml_escape_text(dep_name)
    safe_text = xml_escape_body(_dep_output_text(dep_result))
    # Only the kind is shown: the detector and reason are operator diagnostics, and a model that reads
    # them tends to relay them as events in the user's systems.
    stopped = f' status="stopped" stop="{xml_escape_text(dep_result.stop.kind)}"' if dep_result.stop else ""
    return f'<upstream_agent name="{safe_name}"{stopped}>\n{safe_text}\n</upstream_agent>'


# Worded by what the content is, not by how it arrived: it covers a marked <upstream_agent> block and text a
# prompt node inserted into the task with ``upstream('name')``.
UPSTREAM_STOPPED_NOTICE = (
    "<upstream_notice>\n"
    "An upstream agent was ended early by a runtime limit, so what came from it (an <upstream_agent> block marked "
    'status="stopped", or text inserted into your task) is partial or empty. Report only what it contains and say '
    "that it is incomplete. The stop is not an event in any system: never report it as a finding or an incident, "
    "and never advise actions because of it.\n"
    "</upstream_notice>"
)


def inherited_stop(dep_results: Iterable[RunResult]) -> RunStop | None:
    """The first stop among *dep_results*; a pure text transform (prompt node) is only as complete as its inputs."""
    return next((r.stop for r in dep_results if r.stop is not None), None)


def upstream_stopped_notice(dep_results: Iterable[RunResult]) -> str | None:
    """The standing instruction for consumers of a stopped upstream, or ``None`` when none stopped."""
    return UPSTREAM_STOPPED_NOTICE if inherited_stop(dep_results) is not None else None
