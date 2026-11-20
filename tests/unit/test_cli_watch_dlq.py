"""`abt watch dlq list|replay`: option rules, output and exit codes against a fake queue."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

from click.testing import CliRunner

from abt.cli.watch.dlq import dlq_group
from abt.watch.queue import DeadLetter, ReplayResult


def _text(result) -> str:
    """Output without ANSI: rich-click colours option names inside its error box when the CI env forces colour."""
    return re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def _invoke(args: list[str], queue: MagicMock):
    queue.ping = AsyncMock(return_value=None)
    queue.close = AsyncMock(return_value=None)
    with patch("abt.watch.queue.RedisQueue", return_value=queue):
        return CliRunner().invoke(dlq_group, args)


def _letter(entry_id: str = "1-0", wire: dict | None = None) -> DeadLetter:
    return DeadLetter(
        entry_id=entry_id, wire=wire or {"selector": "wf"}, delivery_count=5, reason="max_deliveries", original_id="0-1"
    )


class TestList:
    def test_prints_one_line_per_entry(self) -> None:
        queue = MagicMock()
        queue.dead_letters = AsyncMock(return_value=[_letter("1-0"), _letter("2-0", {"kind": "agent", "agent": "bot"})])
        result = _invoke(["list", "--queue", "redis://x"], queue)
        assert result.exit_code == 0
        assert "1-0  target=wf  deliveries=5  reason=max_deliveries  original=0-1" in result.output
        assert "2-0  target=bot" in result.output

    def test_empty_dlq(self) -> None:
        queue = MagicMock()
        queue.dead_letters = AsyncMock(return_value=[])
        result = _invoke(["list", "--queue", "redis://x"], queue)
        assert result.exit_code == 0 and "empty" in result.output

    def test_unreachable_queue_is_a_usage_error(self) -> None:
        queue = MagicMock()
        queue.dead_letters = AsyncMock()
        queue.ping = AsyncMock(side_effect=ConnectionError("refused"))
        queue.close = AsyncMock(return_value=None)
        with patch("abt.watch.queue.RedisQueue", return_value=queue):
            result = CliRunner().invoke(dlq_group, ["list", "--queue", "redis://x"])
        assert result.exit_code != 0 and "Cannot reach queue" in result.output


class TestReplay:
    def test_needs_ids_or_all_but_not_both(self) -> None:
        for args in ([], ["--id", "1-0", "--all"]):
            result = _invoke(["replay", "--queue", "redis://x", *args], MagicMock())
            assert result.exit_code != 0 and "--id (one or more) or --all" in _text(result)

    def test_limit_needs_all(self) -> None:
        result = _invoke(["replay", "--queue", "redis://x", "--id", "1-0", "--limit", "2"], MagicMock())
        assert result.exit_code != 0 and "--limit only applies with --all" in _text(result)

    def test_all_replays_and_reports(self) -> None:
        queue = MagicMock()
        queue.replay_dead_letters = AsyncMock(return_value=ReplayResult(replayed=["1-0"], skipped={"2-0": "why"}))
        result = _invoke(["replay", "--queue", "redis://x", "--all", "--limit", "5"], queue)
        assert result.exit_code == 0
        queue.replay_dead_letters.assert_awaited_once_with(entry_ids=None, limit=5)
        assert "replayed 1-0" in result.output and "skipped  2-0: why" in result.output

    def test_a_requested_id_that_was_not_replayed_fails_the_command(self) -> None:
        queue = MagicMock()
        queue.replay_dead_letters = AsyncMock(
            return_value=ReplayResult(replayed=[], skipped={"9-9": "not in the dead-letter stream"})
        )
        result = _invoke(["replay", "--queue", "redis://x", "--id", "9-9"], queue)
        assert result.exit_code == 1
        queue.replay_dead_letters.assert_awaited_once_with(entry_ids=["9-9"], limit=None)
