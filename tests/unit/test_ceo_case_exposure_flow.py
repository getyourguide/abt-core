"""Flow-level test: full compile -> workflow dispatch -> exposure flow for the "CEO case"
in `tests/fixtures/workflow_project`: a branch's downstream nodes each fire their own exposures.

The order and branching live in ``tests/fixtures/workflow_project/workflows/support_ticket.yaml``. The entrypoint
under test is ``abt dispatch -s support_ticket``, and the branch is chosen by ``triage``'s own
``output_schema`` (``routing.TriageRoute``) through a conditional edge, not by an LLM classify call.

Gherkin (written before the fixture, per the quality bar):

    Given the compiled ``tests/fixtures/workflow_project`` project's ``support_ticket`` workflow
        (``START -> triage -{output.route}-> refund[refund_api] / escalate[pagerduty]
        -> close-ticket[ticket_writeback] -> END``)
    When the ticket is refund-shaped and ``abt dispatch -s support_ticket`` runs
    Then exactly ``refund_api`` and ``ticket_writeback`` fire — never ``pagerduty``.

    Given the same workflow
    When the ticket is outage-shaped and ``abt dispatch -s support_ticket`` runs
    Then exactly ``pagerduty`` and ``ticket_writeback`` fire — never ``refund_api``.

Only the I/O boundaries are mocked (per-node LLM turns and the exposure dispatcher itself) —
compilation, workflow validation, the executor's edge walk (including dead-edge propagation for
the untaken branch and the fan-in on ``close-ticket``), and the on-node-success exposure walk
(`abt.exposures.firing`) all run for real against the real compiled manifest, so this is the
flow-level guard the unit fixtures (mocking one layer at a time) cannot provide on their own.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from abt.artifacts import compile_manifest
from abt.commands.dispatch_run import run_manifest_workflow
from abt.contracts.types import RunResult
from abt.core.components.stream_processor import StreamRunOutcome
from abt.profiles.models import ProfileTarget

_WORKFLOW_PROJECT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "workflow_project"
_PROFILE = ProfileTarget(type="anthropic", model_id="m", region="", temperature=0.0, max_tokens=100)


def _base_kw(mock_sources: dict[str, str]) -> dict:
    return {
        "merged_template_vars": {},
        "providers_dir": _WORKFLOW_PROJECT / "providers",
        "skip_sources": False,
        "context_file": None,
        "target": None,
        "profiles_dir": None,
        "workspace": None,
        "final_response": False,
        "show_llm_output": False,
        "output_sink": None,
        "mock_sources": mock_sources,
        "profile": _PROFILE,
        "publish_profile_env": False,
    }


async def _run_support_ticket(*, ticket_text: str, selected_route: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Dispatch the ``support_ticket`` workflow, mocking only the LLM + exposure boundaries.

    Returns ``((agent_name, exposure_name) pairs the real on-node-success walk fired, in firing
    order, and the node execution order)``.
    """
    manifest = compile_manifest(_WORKFLOW_PROJECT)
    ran: list[str] = []

    async def _fake_stream(*args, agent_name: str | None = None, **kwargs) -> StreamRunOutcome:
        name = agent_name or (args[0].name if args else "?")
        ran.append(name)
        # ``triage`` declares output_schema: routing.TriageRoute — the conditional edge reads
        # ``output.route`` off the parsed structured output, so the branch is chosen by what
        # this text validates into.
        text = f'{{"route": "{selected_route}", "summary": "{ticket_text}"}}' if name == "triage" else f"{name}-output"
        return StreamRunOutcome(True, "", text, False, (), 0, 0)

    fired: list[tuple[str, str]] = []

    async def _fake_dispatch_exposure(exposure, *, result: RunResult, **kwargs) -> None:
        fired.append((result.agent_name or "", exposure.name))

    with (
        patch("abt.core.components.stream_processor.run_agent_stream", side_effect=_fake_stream),
        patch("abt.core.orchestrator.create_agent_from_config", return_value=object()),
        patch(
            "abt.exposures.dispatcher.dispatch_exposure", new_callable=AsyncMock, side_effect=_fake_dispatch_exposure
        ),
    ):
        result = await run_manifest_workflow(
            "support_ticket",
            manifest=manifest,
            project_root=str(_WORKFLOW_PROJECT),
            **_base_kw({"ticket": ticket_text}),
        )

    assert result.ok, result.error
    return fired, ran


@pytest.mark.asyncio
async def test_refund_shaped_ticket_fires_only_refund_branch_exposures() -> None:
    fired, ran = await _run_support_ticket(ticket_text="please refund my last charge", selected_route="refund")

    assert ran == ["triage", "refund", "close-ticket"]  # escalate is dead, never executed
    fired_exposures = {name for _, name in fired}
    assert fired_exposures == {"refund_api", "ticket_writeback"}
    assert "pagerduty" not in fired_exposures
    by_exposure = {name: agent for agent, name in fired}
    assert by_exposure["refund_api"] == "refund"
    assert by_exposure["ticket_writeback"] == "close-ticket"


@pytest.mark.asyncio
async def test_outage_shaped_ticket_fires_only_escalate_branch_exposures() -> None:
    fired, ran = await _run_support_ticket(ticket_text="prod is down, please page oncall", selected_route="escalate")

    assert ran == ["triage", "escalate", "close-ticket"]  # refund is dead, never executed
    fired_exposures = {name for _, name in fired}
    assert fired_exposures == {"pagerduty", "ticket_writeback"}
    assert "refund_api" not in fired_exposures
    by_exposure = {name: agent for agent, name in fired}
    assert by_exposure["pagerduty"] == "escalate"
    assert by_exposure["ticket_writeback"] == "close-ticket"


@pytest.mark.asyncio
async def test_close_ticket_fan_in_runs_once_with_only_the_taken_branch() -> None:
    """Rule 3+4 at flow grain: the fan-in node does not wait for the branch that went dead."""
    fired, ran = await _run_support_ticket(ticket_text="please refund my last charge", selected_route="refund")

    assert ran.count("close-ticket") == 1
    assert [name for _, name in fired].count("ticket_writeback") == 1
