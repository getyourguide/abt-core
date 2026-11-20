"""Entry-agent ``approvals:`` rendering for workflow dispatch."""

from __future__ import annotations

from abt.commands.dispatch_run.confirmation_wiring import _render_agent_approvals_raw
from abt.context import VarCallable


def test_render_agent_approvals_raw_renders_option_vars() -> None:
    raw = {"use": "cli", "options": {"channel": "{{ var('ch') }}"}, "bypass": None}
    rendered = _render_agent_approvals_raw(raw, var_callable=VarCallable({"ch": "support-leads"}))
    assert rendered["options"]["channel"] == "support-leads"
    assert rendered["use"] == "cli"
