#!/usr/bin/env python3
"""CLI entry point for abt-core."""

from __future__ import annotations

import signal
import sys

import rich_click as click
from click.exceptions import Exit

from abt.cli._abt_errors import echo_abt_error
from abt.cli._lazy_group import LazyClickGroup
from abt.cli._logging import _configure_cli_logging
from abt.cli._ui import plain
from abt.exceptions import AbtError
from abt.infra.concurrency import DEFAULT_THREADS, set_threads_budget
from abt.infra.env import load_dot_env

click.rich_click.TEXT_MARKUP = "rich"
click.rich_click.SHOW_ARGUMENTS = True
click.rich_click.GROUP_ARGUMENTS_OPTIONS = True


@click.group(
    invoke_without_command=True,
    no_args_is_help=False,
    cls=LazyClickGroup,
)
@click.version_option(package_name="abt-core", prog_name="abt")
@click.option(
    "--threads",
    "threads",
    type=click.IntRange(min=1),
    default=None,
    show_default=False,
    help=(
        f"Global concurrency budget shared across MCP fetches, retrievers, "
        f"and hooks (default: {DEFAULT_THREADS}, env: ABT_THREADS). "
        "Subsystems still honor their own finer-grained knobs but cannot exceed this."
    ),
)
@click.option(
    "--load-dot-env",
    "load_dot_env_flag",
    is_flag=True,
    default=False,
    envvar="ABT_LOAD_DOT_ENV",
    help=(
        "Load a .env file (nearest ancestor of the current directory) into the environment "
        "before resolving the project. Real environment variables always take precedence."
    ),
)
@click.pass_context
def _cli(ctx: click.Context, threads: int | None, load_dot_env_flag: bool) -> None:
    # Subcommands reconfigure via prepare_cli_logging; keep the root group quiet.
    _configure_cli_logging(debug=False, final_response=False)
    if load_dot_env_flag:
        load_dot_env()
    if threads is not None:
        set_threads_budget(threads)
    if ctx.invoked_subcommand is None:
        plain(ctx.get_help())
        ctx.exit(1)


def main() -> None:
    from abt.infra.observability.config import is_observability_enabled
    from abt.infra.observability.event_bridge import install_event_bridge

    if is_observability_enabled():
        install_event_bridge()
    # SIGTERM kills a Python process without running any `finally`; as a KeyboardInterrupt, like Ctrl-C, it lets a
    # run stop its tool processes and delete their environments. `abt watch` installs its own graceful handler.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        rv = _cli.main(prog_name="abt", args=sys.argv[1:], standalone_mode=False)
    except Exit as e:
        sys.exit(e.exit_code)
    except click.Abort:
        click.secho("Aborted!", fg="red", err=True)
        sys.exit(1)
    except click.ClickException as e:
        e.show()
        sys.exit(e.exit_code)
    except AbtError as e:
        echo_abt_error(e)
        sys.exit(e.exit_code)
    except OSError as e:
        from abt.infra.io.workspace import workspace_write_error

        typed = workspace_write_error(e)
        if typed is None:
            raise
        echo_abt_error(typed)
        sys.exit(typed.exit_code)
    if isinstance(rv, int):
        sys.exit(rv)


__all__ = ["main"]
