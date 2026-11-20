"""Run one benchmark case once on one side, and record what came out."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from abt.contracts.bench import current_installed_stubs, current_stubbed_tools
from abt.contracts.types import RunResult
from abt.evaluation.checks import tools_called
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.bench.models import Benchmark, Case
    from abt.runner import AbtRunner

logger = get_logger(__name__)

#: Errors worth retrying: they say nothing about the workflow, only about the provider.
_INFRA_MARKERS = ("429", "throttl", "rate limit", "ratelimit", "too many requests", "503", "502", "overloaded")
_INFRA_RETRIES = 2


@dataclass
class Side:
    """One side of the comparison: a compiled project (candidate checkout or baseline worktree)."""

    name: str  # short, for tables: "main", "your changes"
    label: str  # full ref: "feat/x @ a1b2c3d + uncommitted"
    manifest: WritableManifest
    runner: AbtRunner
    node_kinds: dict[str, str] = field(default_factory=dict)


@dataclass
class NodeOutput:
    text: str
    structured: Any = None
    tools: frozenset[str] = frozenset()
    tokens: int = 0


@dataclass
class RunRecord:
    ok: bool
    error: str = ""
    infra_error: bool = False
    #: Agent nodes that ran, by name (a node that ran more than once keeps its last output).
    nodes: dict[str, NodeOutput] = field(default_factory=dict)
    path: tuple[str, ...] = ()
    tokens: int = 0
    elapsed: float = 0.0
    #: ``stub_tools`` names that were swapped in for a real tool during this run.
    stubs_installed: frozenset[str] = frozenset()
    # Keyword-only and last, so existing positional calls keep their meaning.
    input_tokens: int = field(default=0, kw_only=True)
    output_tokens: int = field(default=0, kw_only=True)
    #: Wall-clock start (epoch seconds), so a run's place in the sequence can be told from its row.
    started_at: float = field(default=0.0, kw_only=True)


def _walk(rr: RunResult, seen: set[int], out: list[RunResult]) -> None:
    """Post-order walk of the result tree (upstream nodes first), each result once."""
    if id(rr) in seen:
        return
    seen.add(id(rr))
    for dep in rr.dep_results:
        _walk(dep, seen, out)
    out.append(rr)


def record_from_result(rr: RunResult, *, node_kinds: dict[str, str], elapsed: float) -> RunRecord:
    ordered: list[RunResult] = []
    _walk(rr, set(), ordered)
    nodes: dict[str, NodeOutput] = {}
    path: list[str] = []
    for node in ordered:
        name = node.agent_name
        if not name or node_kinds.get(name, "agent") != "agent":
            continue
        own_tokens = node.input_tokens + node.output_tokens
        nodes[name] = NodeOutput(
            text=node.text, structured=node.structured, tools=tools_called(node), tokens=own_tokens
        )
        if name not in path:
            path.append(name)
    return RunRecord(
        ok=bool(rr.ok) and not rr.error,
        error=rr.error or "",
        nodes=nodes,
        path=tuple(path),
        tokens=rr.total_input_tokens + rr.total_output_tokens,
        input_tokens=rr.total_input_tokens,
        output_tokens=rr.total_output_tokens,
        elapsed=elapsed,
    )


def _is_infra_error(message: str) -> bool:
    low = message.lower()
    return any(marker in low for marker in _INFRA_MARKERS)


async def execute_case(side: Side, bench: Benchmark, case: Case) -> RunRecord:
    """Run *case* once on *side*; retry provider errors, never send anything."""
    # The record covers the whole span, retries and backoff included: that is how long the case took to answer.
    started, started_at = time.monotonic(), time.time()
    for attempt in range(_INFRA_RETRIES + 1):
        stub_token = current_stubbed_tools.set(bench.stub_responses())
        installed: set[str] = set()
        installed_token = current_installed_stubs.set(installed)
        try:
            res = await side.runner.ainvoke(
                ["dispatch", "-s", bench.workflow],
                prompt=case.prompt,
                vars=dict(case.vars) or None,
                mock_sources=dict(case.sources) or None,
                bypass_approvals="deny",
                skip_exposures=True,
                quiet=True,
                no_progress=True,
                show_llm_output=False,
                checkpoint_ephemeral=True,
            )
            rr, error = (res.result if isinstance(res.result, RunResult) else None), res.exception
        finally:
            current_installed_stubs.reset(installed_token)
            current_stubbed_tools.reset(stub_token)
        elapsed = time.monotonic() - started
        if rr is not None:
            record = record_from_result(rr, node_kinds=side.node_kinds, elapsed=elapsed)
        else:
            message = str(error) if error else "run returned no result"
            record = RunRecord(ok=False, error=message, elapsed=elapsed)
        record.stubs_installed = frozenset(installed)
        record.started_at = started_at
        if record.ok or not _is_infra_error(record.error):
            return record
        if attempt < _INFRA_RETRIES:
            logger.warning(
                "bench: provider error on %r (attempt %d), retrying: %s", case.name, attempt + 1, record.error
            )
            await asyncio.sleep(2 * (attempt + 1))
            continue
        record.infra_error = True
        return record
    raise AssertionError("unreachable")  # pragma: no cover


__all__ = ["NodeOutput", "RunRecord", "Side", "execute_case", "record_from_result"]
