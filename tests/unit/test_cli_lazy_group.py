"""Every click.Command defined in a public abt.cli.* module must be wired into
LazyClickGroup's registry.

Regression test: `abt lint` shipped as a fully implemented, documented CLI
command (`src/abt/cli/lint.py`, `_lint_cmd`) but was never added to
`_COMMAND_IMPORTS`, so `abt lint` raised "No such command" for every user
despite the code existing. A test that only parametrizes over
`_COMMAND_IMPORTS` itself can't catch this — it just silently has one fewer
case. This test instead scans every public `abt.cli.*` module for
top-level-defined Command/Group objects and asserts each one is reachable
through the registry.
"""

from __future__ import annotations

import re
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

import abt.cli as cli_pkg
from abt.cli import _cli
from abt.cli._lazy_group import _COMMAND_HELP, _COMMAND_IMPORTS, LazyClickGroup

# Matches a top-level `@click.command(...)` / `@click.group(...)` decorator (possibly
# spanning multiple lines) followed by the `def NAME(` it decorates. Deliberately source-
# based rather than introspecting live objects: a bound click.Command instance's
# `__module__` resolves to the *class's* defining module (rich_click.rich_command), not
# the module that constructed it, so runtime introspection can't tell "defined here" from
# "imported from elsewhere".
_DECORATOR_RE = re.compile(r"^@click\.(?:command|group)\(", re.MULTILINE)
_DEF_RE = re.compile(r"^def (\w+)\(", re.MULTILINE)


def _top_level_command_names(source: str) -> list[str]:
    names = []
    for deco in _DECORATOR_RE.finditer(source):
        m = _DEF_RE.search(source, deco.end())
        if m:
            names.append(m.group(1))
    return names


def _public_command_module_paths() -> list[Path]:
    # `cli/watch/*.py` subcommands are registered one level deeper, on `watch_group`
    # itself (not in `_COMMAND_IMPORTS`) — a different, already-exercised mechanism.
    # This scan targets the flat top-level registry where the actual regression
    # (`abt lint` never wired in) happened.
    cli_dir = Path(cli_pkg.__file__).parent
    return sorted(p for p in cli_dir.glob("*.py") if not p.stem.startswith("_"))


def test_every_top_level_command_object_is_registered() -> None:
    registered_attrs = {attr for _mod, attr in _COMMAND_IMPORTS.values()}
    unregistered = []
    for path in _public_command_module_paths():
        for name in _top_level_command_names(path.read_text()):
            if name not in registered_attrs:
                unregistered.append(f"{path}:{name}")
    assert not unregistered, f"Command objects defined but not wired into _COMMAND_IMPORTS: {unregistered}"


@pytest.mark.parametrize("name", sorted(_COMMAND_IMPORTS))
def test_command_resolves_to_a_click_command(name: str) -> None:
    group = LazyClickGroup()
    cmd = group.get_command(click.Context(click.Group()), name)
    assert isinstance(cmd, click.Command)


def test_every_command_has_a_help_blurb() -> None:
    assert set(_COMMAND_IMPORTS) == set(_COMMAND_HELP)


@pytest.mark.parametrize("name", sorted(_COMMAND_IMPORTS))
def test_command_help_invokes_without_error(name: str) -> None:
    result = CliRunner().invoke(_cli, [name, "--help"])
    assert result.exit_code == 0, result.output
