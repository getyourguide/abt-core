"""A failed compile closes the event bracket without announcing a manifest."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts.compile import compile_manifest
from abt.cli._reporter import CliReporter
from abt.contracts.events import CompileFinished, EventBus, get_event_bus


def test_failed_compile_emits_finished_with_ok_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_request: object) -> None:
        raise ValueError("Unknown agent in selector 'nope'")

    monkeypatch.setattr("abt.artifacts.compile_workflow.run_compile_workflow", _boom)
    seen: list[CompileFinished] = []
    unsubscribe = get_event_bus().subscribe_type(CompileFinished, seen.append)
    try:
        with pytest.raises(ValueError, match="Unknown agent"):
            compile_manifest(tmp_path, compile_selector="nope", use_partial_parse=False)
    finally:
        unsubscribe()
    assert [(e.n_agents, e.ok) for e in seen] == [(0, False)]


def test_cli_reporter_prints_manifest_ready_only_when_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = EventBus()
    monkeypatch.setattr("abt.cli._reporter.get_event_bus", lambda: bus)
    unsubscribe = CliReporter().subscribe_to_bus()
    try:
        bus.emit(CompileFinished(n_agents=0, ok=False))
        assert capsys.readouterr().err == ""
        bus.emit(CompileFinished(n_agents=3))
        assert "Manifest ready (3 agents)." in capsys.readouterr().err
    finally:
        unsubscribe()
