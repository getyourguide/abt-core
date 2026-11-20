"""Click helpers driven by :data:`abt.commands.flags.FLAG_REGISTRY`."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

import rich_click as click

from abt.cli._logging import _configure_cli_logging
from abt.cli._ui import warn
from abt.commands.flags import (
    cli_overrides_from_params,
    effective_debug,
    invocation_flags_scope,
    registry_specs_for_command,
    require_invocation_flags,
    unknown_project_flags_message,
)
from abt.contracts.flags import InvocationFlags

_STATELESS_HELP = (
    "Compile and run in an auto-created temp workspace outside the project checkout; "
    "never write project target/. The temp directory is removed on exit. "
    "Takes precedence over --workspace when both are set."
)
_ARTIFACT_DIR_HELP = "Copy the final run_results/<run_id>/ directory here before stateless cleanup."
_LAZY_HELP = (
    "Skip rewriting target/context/ if it already exists (faster; may be stale). "
    "Default follows ABT_LAZY_CONTEXT when omitted."
)
_LIVE_HELP = (
    "Also list MCP tools from their servers, include test_suites in manifest.json, and fail when a server "
    "is unreachable or an external-context / remote-skill fetch fails (default: warn). Slower. "
    "--no-live overrides a project default. Default follows "
    "flags.live_compile / ABT_LIVE_COMPILE when omitted."
)
_NO_PARTIAL_PARSE_HELP = "Disable partial_parse.msgpack reuse; always run a full compile."
_FAIL_FAST_HELP: dict[str, str] = {
    "test": "Stop after the first failed test case (default: run all matching cases)",
}
_DEBUG_HELP = "Display debug logging during abt execution. Default follows flags.debug / ABT_DEBUG when omitted."


def build_cli_flag_overrides(*, command: str, **click_params: Any) -> dict[str, Any]:
    """Build the CLI override map for :func:`~abt.commands.flags.resolve_invocation_flags`."""
    return cli_overrides_from_params(command, click_params)


def prepare_cli_logging(
    *,
    project_root: str,
    command: str,
    final_response: bool,
    cli_overrides: Mapping[str, Any],
) -> None:
    """Configure terminal logging from merged invocation flags (CLI/env/yaml)."""
    _configure_cli_logging(
        debug=effective_debug(
            None,
            project_root=project_root,
            command=command,
            cli=cli_overrides,
        ),
        final_response=final_response,
    )
    # Every command routes through here once per invocation, so a typo in flags: is reported once, not per read.
    message = unknown_project_flags_message(project_root)
    if message:
        warn(message)


@contextmanager
def cli_invocation_scope(
    *,
    project_root: str,
    command: str,
    cli_overrides: dict[str, Any] | None = None,
) -> Iterator[InvocationFlags]:
    """Resolve and bind project ``flags:`` for one CLI command invocation."""
    with invocation_flags_scope(project_root=project_root, command=command, cli=cli_overrides):
        yield require_invocation_flags()


def flags_click_options_for(command: str) -> Callable[[Callable[..., object]], Callable[..., object]]:
    """Attach registry-backed CLI flags for *command* (innermost options applied first)."""
    from abt.commands.flags import FLAG_REGISTRY

    def _decorate(func: Callable[..., object]) -> Callable[..., object]:
        specs = {spec.name: spec for spec in registry_specs_for_command(command)}

        def _attach(name: str, wrapped: Callable[..., object]) -> Callable[..., object]:
            if name not in specs:
                return wrapped
            if name == "lazy_context":
                return click.option(
                    "--lazy/--no-lazy",
                    default=None,
                    help=_LAZY_HELP,
                )(wrapped)
            if name == "debug":
                return click.option(
                    "--debug/--no-debug",
                    default=None,
                    help=_DEBUG_HELP,
                )(wrapped)
            if name == "live_compile":
                return click.option(
                    "--live/--no-live",
                    "live_compile",
                    default=None,
                    help=_LIVE_HELP,
                )(wrapped)
            if name == "partial_parse":
                return click.option(
                    "--no-partial-parse",
                    is_flag=True,
                    default=False,
                    help=_NO_PARTIAL_PARSE_HELP,
                )(wrapped)
            if name == "fail_fast":
                help_text = _FAIL_FAST_HELP.get(command, "Stop after the first failure.")
                return click.option("--fail-fast", is_flag=True, default=False, help=help_text)(wrapped)
            if name == "stateless":
                return click.option(
                    "--stateless/--no-stateless",
                    default=None,
                    help=_STATELESS_HELP,
                )(wrapped)
            if name == "artifact_dir":
                return click.option(
                    "--artifact-dir",
                    "artifact_dir",
                    default=None,
                    metavar="PATH",
                    help=_ARTIFACT_DIR_HELP,
                )(wrapped)
            return wrapped

        for spec in reversed(FLAG_REGISTRY):
            if spec.name in specs and (spec.cli_flag or spec.cli_kwarg) and not spec.project_only:
                func = _attach(spec.name, func)
        return func

    return _decorate


__all__ = [
    "build_cli_flag_overrides",
    "cli_invocation_scope",
    "flags_click_options_for",
    "prepare_cli_logging",
]
