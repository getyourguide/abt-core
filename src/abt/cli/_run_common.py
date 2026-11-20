"""Shared CLI helpers for ``abt run`` / ``abt test`` outcome printing."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import orjson

from abt.cli._ui import error, hint, plain
from abt.infra.cli_logging import last_cli_log_file
from abt.infra.debug_log import is_debug_log_enabled
from abt.infra.terminal_style import styled, use_color

if TYPE_CHECKING:
    from abt.testing.models import TestCaseResult


def _final_result_text(result: object) -> str:
    """Render the final ``--final-response`` text: pretty-printed JSON when structured."""
    structured = getattr(result, "structured", None)
    if structured is not None:
        try:
            return orjson.dumps(structured, option=orjson.OPT_INDENT_2, default=str).decode("utf-8")
        except TypeError:
            pass
    result_text = getattr(result, "text", "")
    return result_text if isinstance(result_text, str) else ""


def emit_cli_agent_run_outcome(result: object, *, final_response: bool) -> int:
    """Print footnote / errors to stderr and optional final text to stdout; return exit code."""
    last_text = ""
    if final_response:
        result_text = _final_result_text(result)
        if result_text.strip():
            last_text = result_text
    footnote = getattr(result, "footnote", None)
    uc = use_color(sys.stderr)
    if footnote and not final_response:
        if uc:
            plain("\n" + styled(str(footnote), fg="yellow", dim=True, use_c=True), err=True)
        else:
            plain(f"\n{footnote}", err=True)
    any_failed = not getattr(result, "ok", False) and bool(getattr(result, "error", None))
    err = getattr(result, "error", None)
    if any_failed and err:
        error(str(err))
        # The console drops tracebacks while a log file keeps them; --debug prints them.
        log_file = last_cli_log_file()
        if log_file is not None and not is_debug_log_enabled():
            hint(f"Full traceback: {log_file}, or re-run with --debug.")
    if final_response and not any_failed and last_text:
        sys.stdout.write(last_text)
        if not last_text.endswith("\n"):
            sys.stdout.write("\n")
    return 1 if any_failed else 0


def render_test_outcome(results: list[TestCaseResult], *, final_response: bool) -> int:
    """Print the ``abt test`` report; return the exit code."""
    from abt.testing.reporter import print_report

    if not results:
        return 0
    if not final_response:
        print_report(results)
    return 0 if all(r.passed for r in results) else 1
