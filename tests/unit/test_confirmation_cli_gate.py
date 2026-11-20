"""Unit tests for CliConfirmationGate."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from abt.commands.run import CliConfirmationGate
from abt.contracts.confirmation import ConfirmationRequest


def _req(tool_name: str = "exec_cmd", args: dict | None = None) -> ConfirmationRequest:
    return ConfirmationRequest(
        request_id="req1",
        agent_name="ops-bot",
        tool_name=tool_name,
        tool_args=args or {"target": "prod"},
    )


@pytest.mark.asyncio
async def test_cli_gate_approve() -> None:
    gate = CliConfirmationGate()
    with patch("click.confirm", return_value=True):
        decision = await gate.request(_req())
    assert decision.approved is True


@pytest.mark.asyncio
async def test_cli_gate_deny() -> None:
    gate = CliConfirmationGate()
    with patch("click.confirm", return_value=False):
        decision = await gate.request(_req())
    assert decision.approved is False


@pytest.mark.asyncio
async def test_cli_gate_prompt_includes_tool_name() -> None:
    gate = CliConfirmationGate()
    captured: list[str] = []

    def _mock_confirm(prompt: str, default: bool = False) -> bool:
        captured.append(prompt)
        return True

    with patch("click.confirm", side_effect=_mock_confirm):
        await gate.request(_req("restart_service", {"host": "web-01"}))

    assert captured
    assert "restart_service" in captured[0]


@pytest.mark.asyncio
async def test_cli_gate_prompt_includes_args() -> None:
    gate = CliConfirmationGate()
    captured: list[str] = []

    def _mock_confirm(prompt: str, default: bool = False) -> bool:
        captured.append(prompt)
        return False

    with patch("click.confirm", side_effect=_mock_confirm):
        await gate.request(_req("delete_records", {"table": "users", "where": "active=0"}))

    assert "table" in captured[0] or "users" in captured[0]


@pytest.mark.asyncio
async def test_cli_gate_empty_args_no_crash() -> None:
    gate = CliConfirmationGate()
    with patch("click.confirm", return_value=True):
        decision = await gate.request(_req("simple_tool", {}))
    assert decision.approved is True


@pytest.mark.asyncio
async def test_cli_gate_auto_approve_skips_prompt() -> None:
    """--yes flag: auto_approve=True approves without calling click.confirm."""
    gate = CliConfirmationGate(auto_approve=True)
    with patch("click.confirm") as mock_confirm:
        decision = await gate.request(_req())
    assert decision.approved is True
    mock_confirm.assert_not_called()


@pytest.mark.asyncio
async def test_cli_gate_calls_sink_on_request_and_resolved() -> None:
    """Gate notifies the sink so RichProgressSink can stop its spinner."""
    from unittest.mock import MagicMock

    sink = MagicMock()
    gate = CliConfirmationGate(sink=sink)
    req = _req()
    with patch("click.confirm", return_value=True):
        await gate.request(req)
    sink.on_confirmation_request.assert_called_once_with(req)
    sink.on_confirmation_resolved.assert_called_once_with(req.request_id, approved=True)


@pytest.mark.asyncio
async def test_cli_gate_auto_approve_also_calls_sink() -> None:
    """Even with auto_approve=True the sink gets the callbacks."""
    from unittest.mock import MagicMock

    sink = MagicMock()
    gate = CliConfirmationGate(sink=sink, auto_approve=True)
    req = _req()
    await gate.request(req)
    sink.on_confirmation_request.assert_called_once_with(req)
    sink.on_confirmation_resolved.assert_called_once_with(req.request_id, approved=True)
