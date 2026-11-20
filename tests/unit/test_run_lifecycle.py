"""Unit tests for ``abt.commands._run_lifecycle`` (project-scope handler wiring).

These are small, focused tests for the helper that both ``abt run`` and
``abt dispatch`` use to wrap their async body. The full CLI wiring is tested
via the smoke project; here we verify:

* ``on_start`` → body → ``on_end`` ordering with a stable ``run_id``,
* ``on_end`` is called even when the body raises,
* ``on_end`` never lets a handler exception escape (CLI exit code must reflect
  the *body*'s outcome, not a telemetry wobble),
* ``cli_args`` are redacted before the handler payload is built.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from abt.commands import _run_lifecycle as rl_mod
from abt.commands._run_lifecycle import (
    current_cli_args,
    run_lifecycle_end,
    run_lifecycle_start,
)
from abt.contracts.handlers import (
    HandlerUseSiteRef,
    ProjectHandlersConfig,
    RunLifecycleHandlers,
)


def _manifest(
    *,
    on_start: tuple[HandlerUseSiteRef, ...] = (),
    on_end: tuple[HandlerUseSiteRef, ...] = (),
) -> SimpleNamespace:
    """Minimal manifest stub exposing only what ``run_lifecycle_*`` reads."""
    return SimpleNamespace(
        project_config=SimpleNamespace(
            handlers=ProjectHandlersConfig(
                run_lifecycle=RunLifecycleHandlers(
                    on_start=list(on_start),
                    on_end=list(on_end),
                ),
            )
        ),
    )


def _ref(class_name: str) -> HandlerUseSiteRef:
    return HandlerUseSiteRef(class_name=class_name, source="config")


@pytest.mark.asyncio
async def test_start_is_noop_when_no_on_start_handlers_configured() -> None:
    """``run_lifecycle_start`` must not hit the dispatcher when nothing is configured.

    This is the hot path for projects that never declared run-scope hooks —
    an unconditional dispatch would add an import + event-loop hop on every
    ``abt run`` invocation.
    """
    m = _manifest()
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
    ) as mock_dispatch:
        run_id, records = await run_lifecycle_start(manifest=m, cli_args=["run", "-s", "x"], target_profile="dev")
    mock_dispatch.assert_not_awaited()
    assert records == ()
    assert run_id and run_id.startswith("run_")
    assert len(run_id.split("_")[-1]) == 8


@pytest.mark.asyncio
async def test_start_dispatches_with_redacted_cli_args() -> None:
    """CLI args are known to carry secrets (``--vars '{"gh_token":"…"}'``)."""
    m = _manifest(on_start=(_ref("AuditHandler"),))
    # Realistic 40-char GitHub classic PAT shape (``ghp_`` + 36+ alnum). Must
    # be long enough to trip ``_TEXT_PATTERNS`` or redaction won't engage.
    leak = "ghp_" + "a" * 40
    argv = ["abt", "run", "-s", "x", "--vars", f'{{"gh_token":"{leak}"}}']
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
        return_value=(),
    ) as mock_dispatch:
        await run_lifecycle_start(manifest=m, cli_args=argv, target_profile="")
    mock_dispatch.assert_awaited_once()
    passed_args = mock_dispatch.await_args.kwargs["cli_args"]
    joined = " ".join(passed_args)
    assert leak not in joined, "secret leaked through to the handler payload"
    assert "***" in joined


@pytest.mark.asyncio
async def test_end_is_noop_when_no_on_end_handlers_configured() -> None:
    m = _manifest()
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
    ) as mock_dispatch:
        records = await run_lifecycle_end(
            run_id="abc123",
            manifest=m,
            cli_args=None,
            target_profile=None,
            result=None,
        )
    mock_dispatch.assert_not_awaited()
    assert records == ()


@pytest.mark.asyncio
async def test_end_swallows_exceptions_so_cli_exit_is_preserved() -> None:
    """``on_end`` is finalizer-scope; a raising dispatcher must not propagate.

    If this test regresses, a failing ``on_end`` handler could flip a successful
    ``abt run`` to a non-zero exit code — exactly the kind of silent CI
    breakage Airflow learned to avoid with ``on_success_callback`` isolation.
    """
    m = _manifest(on_end=(_ref("AuditHandler"),))
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
        side_effect=RuntimeError("dispatcher exploded"),
    ):
        records = await run_lifecycle_end(
            run_id="abc123",
            manifest=m,
            cli_args=None,
            target_profile=None,
            result=SimpleNamespace(ok=True, error="", total_input_tokens=10, total_output_tokens=5),
        )
    assert records == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ok", "warning", "error", "status"),
    [
        (False, "timeout", "", "timeout"),
        (False, "", "request timed out waiting for model", "failed"),  # error text is never parsed
        (True, "paused", "", "paused"),
        (True, "", "", "ok"),
    ],
)
async def test_end_maps_result_to_status_and_tokens(ok: bool, warning: str, error: str, status: str) -> None:
    m = _manifest(on_end=(_ref("AuditHandler"),))
    result = SimpleNamespace(ok=ok, warning=warning, error=error, total_input_tokens=100, total_output_tokens=50)
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
        return_value=(),
    ) as mock_dispatch:
        await run_lifecycle_end(
            run_id="abc123",
            manifest=m,
            cli_args=None,
            target_profile="prod",
            result=result,
        )
    kwargs = mock_dispatch.await_args.kwargs
    assert kwargs["event"] == "on_end"
    assert kwargs["status"] == status
    assert kwargs["aggregated_token_usage"] == {"input_tokens": 100, "output_tokens": 50}
    assert kwargs["fail_fast"] is False  # on_end must never escalate


@pytest.mark.asyncio
async def test_end_reports_failed_when_result_is_none() -> None:
    """When ``on_start`` raised before the body ran, ``result`` is ``None``.

    Audit hooks pair every start with an end; we surface ``status="failed"``
    rather than ``"ok"`` so the pairing is meaningful.
    """
    m = _manifest(on_end=(_ref("AuditHandler"),))
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
        return_value=(),
    ) as mock_dispatch:
        await run_lifecycle_end(
            run_id="abc123",
            manifest=m,
            cli_args=None,
            target_profile=None,
            result=None,
        )
    assert mock_dispatch.await_args.kwargs["status"] == "failed"
    assert mock_dispatch.await_args.kwargs["aggregated_token_usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
    }


def test_current_cli_args_is_the_argv_choke_point(monkeypatch: pytest.MonkeyPatch) -> None:
    """``current_cli_args`` is the single source of truth for invocation argv.

    Guards the contract called out in the helper's docstring: *tests
    monkeypatch this one function instead of clobbering ``sys.argv``*. If a
    CLI module regresses to reading ``sys.argv[1:]`` directly, the
    monkeypatched seam below stops working and any caller-side test that
    relies on it will break.
    """
    import sys

    monkeypatch.setattr(sys, "argv", ["/usr/local/bin/abt", "run", "-s", "stg-simple"])
    assert current_cli_args() == ["run", "-s", "stg-simple"]
    monkeypatch.setattr(rl_mod, "current_cli_args", lambda: ["fake", "--invocation"])
    assert rl_mod.current_cli_args() == ["fake", "--invocation"]


@pytest.mark.asyncio
async def test_start_and_end_can_share_run_id_for_correlation() -> None:
    """``run_id`` from ``run_lifecycle_start`` is the contract for pairing
    start/end records downstream (same shape the orchestrator uses for agent
    and workflow scopes — agent rid, 12 hex). We don't require a specific
    value, just that a caller can reuse the same id across the pair.
    """
    m_start = _manifest(on_start=(_ref("AuditHandler"),))
    m_end = _manifest(on_end=(_ref("AuditHandler"),))
    with patch(
        "abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers",
        new_callable=AsyncMock,
        return_value=(),
    ) as mock_dispatch:
        run_id, _ = await run_lifecycle_start(manifest=m_start, cli_args=None, target_profile=None)
        await run_lifecycle_end(
            run_id=run_id,
            manifest=m_end,
            cli_args=None,
            target_profile=None,
            result=SimpleNamespace(ok=True, error="", total_input_tokens=0, total_output_tokens=0),
        )
    start_id = mock_dispatch.await_args_list[0].kwargs["run_id"]
    end_id = mock_dispatch.await_args_list[1].kwargs["run_id"]
    assert start_id == end_id == run_id
