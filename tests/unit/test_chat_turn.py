from __future__ import annotations

import itertools
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from abt.commands.chat.state import ChatSession
from abt.commands.chat.turn import render_node_lines, run_turn
from abt.contracts.types import RunResult
from abt.workflows import WorkflowResource
from abt.workflows.schema import PlainEdge


def _manifest(sources_by_node: dict[str, list[str]] | None = None) -> SimpleNamespace:
    """A minimal stand-in for WritableManifest exercising only what sources.py reads now:
    ``manifest.sources`` (the known-source-name universe) and ``workflows["p"].edges``, where
    each source name feeds its node via a plain ``[source, agent]`` edge.

    Deliberately NOT a bare ``object()``: run_turn computes
    the turn's mock table from the workflow's known sources, so a manifest stub with no
    workflows/sources at all would silently under-test the "sources start mocked" guarantee.
    """
    sources_by_node = sources_by_node or {}
    sources = {name: object() for names in sources_by_node.values() for name in names}
    nodes = list(sources_by_node) or ["solo"]
    edges = [PlainEdge(source=name, target=node) for node, names in sources_by_node.items() for name in names]
    edges.append(PlainEdge(source="START", target=nodes[0]))
    edges += [PlainEdge(source=a, target=b) for a, b in itertools.pairwise(nodes)]
    edges.append(PlainEdge(source=nodes[-1], target="END"))
    workflow = WorkflowResource(
        unique_id="workflow.t.p", name="p", edges=tuple(edges), source_path="workflows/flow.yaml"
    )
    return SimpleNamespace(agents={}, workflows={"p": workflow}, sources=sources, child_map={})


def test_run_turn_shares_thread_id_and_skips_exposures(tmp_path: Path) -> None:
    session = ChatSession(workflow="p", manifest=_manifest(), thread_id="tid-1", project_root=tmp_path)
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["checkpoint_thread_id"] == "tid-1"
    assert captured["checkpoint_backend"] == "sqlite"
    assert captured["skip_exposures"] is True
    assert captured["prompt_override"] == "hello"
    # Regression guard for the double-printing bug: run_turn must
    # never stream the LLM response live -- session.py's _print_turn is the sole place that
    # prints result.text, exactly once, after the node lines. show_llm_output=True here would
    # silently reintroduce a second, earlier, unordered copy of the response text.
    assert captured["show_llm_output"] is False
    assert captured["output_sink"]._stream_llm_output is False
    # Regression guard for the terminal-corruption bug (found testing on a real TTY, not
    # piped stdin): a live-progress sink (RichProgressSink) fights with the REPL's plain
    # input()-based prompt -- checkmark lines interleave with/overwrite "> " and leave the
    # cursor in the wrong place after a turn. session.py's _print_turn owns 100% of a turn's
    # output, so the sink must be fully silent (no LLM streaming AND no progress rendering).
    assert captured["output_sink"]._stream_progress is False


def test_run_turn_dispatches_with_sessions_own_checkpoint_backend(tmp_path: Path) -> None:
    """run_turn must read the checkpoint backend from session.checkpoint_backend -- the single
    source of truth chat.py sets once (memory for --ephemeral, else --checkpoint-backend or
    sqlite) -- rather than deriving it itself from the --ephemeral flag. That single source of
    truth is what keeps the REPL banner and what a turn actually dispatches against from ever
    drifting apart (the bug --ephemeral's routing fix, and then this banner-drift fix,
    addressed in chat.py). A non-default backend name (e.g. an explicit --checkpoint-backend)
    must also pass through unchanged, proving run_turn doesn't reduce it to memory/sqlite."""
    session = ChatSession(
        workflow="p",
        manifest=_manifest(),
        thread_id="tid-1",
        project_root=tmp_path,
        checkpoint_backend="memory",
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["checkpoint_backend"] == "memory"


def test_run_turn_passes_through_a_custom_checkpoint_backend_unchanged(tmp_path: Path) -> None:
    """A non-memory, non-sqlite checkpoint_backend (e.g. from an explicit
    --checkpoint-backend flag) must reach run_manifest_workflow verbatim -- run_turn must not
    collapse it to just memory/sqlite."""
    session = ChatSession(
        workflow="p",
        manifest=_manifest(),
        thread_id="tid-1",
        project_root=tmp_path,
        checkpoint_backend="bedrock_agentcore",
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["checkpoint_backend"] == "bedrock_agentcore"


def test_run_turn_two_calls_share_one_thread_id(tmp_path: Path) -> None:
    session = ChatSession(workflow="p", manifest=_manifest(), thread_id="tid-1", project_root=tmp_path)
    seen_thread_ids = []

    async def _fake(*args, **kwargs):
        seen_thread_ids.append(kwargs["checkpoint_thread_id"])
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "first"))
        asyncio.run(run_turn(session, "second"))

    assert seen_thread_ids == ["tid-1", "tid-1"]


def test_render_node_lines_walks_dep_results_upstream_first() -> None:
    upstream = RunResult(ok=True, agent_name="triage", structured={"route": "escalate"})
    terminal = RunResult(ok=True, agent_name="detect", structured={"severity": "low"}, dep_results=(upstream,))

    lines = render_node_lines(terminal)

    assert lines == ["triage    ▸ route=escalate", "detect    ▸ severity=low"]


def test_render_node_lines_skips_nodes_without_structured_output() -> None:
    terminal = RunResult(ok=True, agent_name="detect", structured=None)

    assert render_node_lines(terminal) == []


def test_render_node_lines_dedupes_shared_upstream_node_in_flattened_dep_results() -> None:
    """Reproduces the REAL shape observed from a live `support_ticket` run: the workflow executor's `_finalize` sets the terminal node's `dep_results` to the
    FULL flat list of every upstream node (here, `(triage, escalate)`), while `escalate`'s OWN
    `dep_results` still carries the exact same `triage` object from when `escalate` itself ran.
    A naive recursive walk visits `triage` twice and prints its line twice. Only
    `triage` has `output_schema`, so only one line should ever be rendered."""
    triage = RunResult(ok=True, agent_name="triage", structured={"route": "escalate"}, run_id="r-triage")
    escalate = RunResult(ok=True, agent_name="escalate", structured=None, dep_results=(triage,), run_id="r-escalate")
    close_ticket = RunResult(
        ok=True,
        agent_name="close-ticket",
        structured=None,
        dep_results=(triage, escalate),
        run_id="r-close-ticket",
    )

    assert render_node_lines(close_ticket) == ["triage    ▸ route=escalate"]


def test_render_node_lines_orders_multiple_structured_nodes_upstream_first_no_dupes() -> None:
    """Same hybrid flat+nested dep_results shape as the reproduction above, but with a second
    node (`escalate`) that also has structured output -- proving dedup doesn't just accidentally
    drop everything, and that ordering stays upstream-first with exactly one line per node."""
    triage = RunResult(ok=True, agent_name="triage", structured={"route": "escalate"}, run_id="r-triage")
    escalate = RunResult(
        ok=True, agent_name="escalate", structured={"paged": "oncall"}, dep_results=(triage,), run_id="r-escalate"
    )
    close_ticket = RunResult(
        ok=True,
        agent_name="close-ticket",
        structured=None,
        dep_results=(triage, escalate),
        run_id="r-close-ticket",
    )

    lines = render_node_lines(close_ticket)

    assert lines == ["triage    ▸ route=escalate", "escalate  ▸ paged=oncall"]


def test_run_turn_mocks_every_known_source_by_default(tmp_path: Path) -> None:
    """CRITICAL regression guard: sources must start MOCKED, not live.

    The workflow source-node fetcher (``build_source_node_fetcher``) fetches a source FOR
    REAL whenever its name is ABSENT from ``mock_sources``. run_turn must pass every known source
    as a key: an empty ``dict(session.mocks)`` for a fresh session would fetch every source live
    (real, authenticated Jira/Slack/HTTP calls) on the very first turn, while ``/source
    list`` printed "mocked" for all of them. Every known source name must be PRESENT in the
    dict, with an empty payload when the user has not set one.
    """
    session = ChatSession(
        workflow="p",
        manifest=_manifest({"triage": ["ticket"], "detect": ["alert"]}),
        thread_id="tid-1",
        project_root=tmp_path,
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["mock_sources"] == {"ticket": "", "alert": ""}


def test_run_turn_uses_stored_mock_payloads_and_omits_only_live_sources(tmp_path: Path) -> None:
    """The complement of the default-mocked guard: a stored ``/source mock`` payload must be
    the one passed through, and ``/source live <name>`` must be the ONLY thing that drops a
    name from the dict (absence is what makes compose fetch it for real)."""
    session = ChatSession(
        workflow="p",
        manifest=_manifest({"triage": ["ticket"], "detect": ["alert"]}),
        thread_id="tid-1",
        project_root=tmp_path,
        mocks={"ticket": "charged twice"},
        live={"alert"},
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["mock_sources"] == {"ticket": "charged twice"}


def test_run_turn_threads_session_workspace_through_to_dispatch(tmp_path: Path) -> None:
    """--workspace was accepted by the CLI, documented as functional, and then dropped on the
    floor (turn.py hardcoded workspace=None). It must reach run_manifest_workflow."""
    session = ChatSession(
        workflow="p",
        manifest=_manifest(),
        thread_id="tid-1",
        project_root=tmp_path,
        workspace=str(tmp_path / "ws"),
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["workspace"] == str(tmp_path / "ws")


def test_run_turn_defaults_workspace_to_none(tmp_path: Path) -> None:
    """No --workspace flag must still mean "orchestrator default", not an invented path."""
    session = ChatSession(workflow="p", manifest=_manifest(), thread_id="tid-1", project_root=tmp_path)
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello"))

    assert captured["workspace"] is None


def test_run_turn_with_a_source_name_sends_the_payload_as_a_source_not_a_prompt(tmp_path: Path) -> None:
    """The heart of the feature: the typed text reaches the workflow as the source payload
    while prompt_override stays None, so the workflow's OWN compiled prompt runs -- the same
    code path production uses."""
    session = ChatSession(
        workflow="p", manifest=_manifest({"triage": ["ticket"]}), thread_id="t", project_root=tmp_path
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "deploy is broken", source_name="ticket"))

    assert captured["prompt_override"] is None
    assert captured["mock_sources"]["ticket"] == "deploy is broken"


def test_run_turn_source_payload_persists_to_the_next_turn(tmp_path: Path) -> None:
    """Values carry over: a source not named on the next turn keeps what it had, so a
    multi-source workflow never makes the user retype every payload each round."""
    session = ChatSession(
        workflow="p",
        manifest=_manifest({"triage": ["ticket"], "detect": ["alert"]}),
        thread_id="t",
        project_root=tmp_path,
    )
    captured: dict = {}

    async def _fake(*args, **kwargs):
        captured.update(kwargs)
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "PROJ-1", source_name="ticket"))
        asyncio.run(run_turn(session, "p2 spike", source_name="alert"))

    assert captured["mock_sources"] == {"ticket": "PROJ-1", "alert": "p2 spike"}


def test_run_turn_records_last_input_for_rerun(tmp_path: Path) -> None:
    session = ChatSession(
        workflow="p", manifest=_manifest({"triage": ["ticket"]}), thread_id="t", project_root=tmp_path
    )

    async def _fake(*args, **kwargs):
        return RunResult(ok=True, text="done")

    with patch("abt.commands.chat.turn.run_manifest_workflow", AsyncMock(side_effect=_fake)):
        import asyncio

        asyncio.run(run_turn(session, "hello", source_name="ticket"))

    assert session.last_input == ("ticket", "hello")
