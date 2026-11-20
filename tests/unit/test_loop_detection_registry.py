"""Tests for loop detection detector registry."""

from __future__ import annotations

from abt.infra.llm.loop_detection import LoopDetectionSettings
from abt.infra.llm.loop_detection.detectors import DetectorEngine


def test_enabled_detector_checks_respects_settings_flags() -> None:
    engine = DetectorEngine(
        LoopDetectionSettings(
            generic_repeat=True,
            poll_no_progress=False,
            ping_pong=False,
            tool_error_repeat=True,
            empty_tool_output=False,
            same_tool_repeat=False,
        )
    )
    checks = engine.detector_checks_with_flags()
    assert len(checks) == 7
    enabled_names = [fn.__name__ for enabled, fn in checks if enabled]
    assert enabled_names == ["_check_generic_repeat", "_check_tool_error_repeat"]
