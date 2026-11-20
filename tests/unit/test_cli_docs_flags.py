"""Every ``--long-flag`` named in the CLI reference must be accepted by some ``abt`` command.

The check is a union over the Click tree, so it catches renamed or removed flags but not a flag
documented under the wrong subcommand. Review the per-command tables by hand when adding rows.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import rich_click as click

from abt.cli import _cli

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_FILES = ("docs/reference/cli.md", "docs/reference/cli-advanced.md")

# Matches a long flag such as ``--no-partial-parse``. The lookbehind rejects a flag glued onto a
# preceding word or hyphen (for example the ``--`` inside ``a--b``), and the trailing class avoids
# capturing a dangling hyphen. Fenced and inline code are scanned alike; the exemptions below
# cover any non-abt tool named in the docs.
_LONG_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*[a-z0-9]")

# Flags that appear in the docs but belong to another tool, so the abt CLI is not expected to accept them.
_NON_ABT_FLAGS: dict[str, str] = {
    "--group": "mkdocs build option in the docs-site note of cli.md, not an abt flag",
}


def _iter_commands(cmd: click.Command) -> Iterator[click.Command]:
    yield cmd
    if isinstance(cmd, click.Group):
        ctx = click.Context(cmd)
        for name in cmd.list_commands(ctx):
            sub = cmd.get_command(ctx, name)
            if sub is not None:
                yield from _iter_commands(sub)


def _accepted_options() -> set[str]:
    # ``--help`` is added by Click at parse time, so it is not in any command's ``params``.
    options = {"--help"}
    for cmd in _iter_commands(_cli):
        for param in cmd.params:
            if isinstance(param, click.Option):
                options.update(param.opts)
                options.update(param.secondary_opts)
    return options


def _documented_flags() -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for rel in DOC_FILES:
        lines = (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            found.extend((rel, lineno, match.group(0)) for match in _LONG_FLAG.finditer(line))
    return found


def test_documented_flags_are_collected_from_the_reference_pages() -> None:
    flags = {flag for _, _, flag in _documented_flags()}
    assert {"--dry-run", "--stateless", "--final-response"} <= flags


def test_every_documented_flag_is_accepted_by_some_abt_command() -> None:
    accepted = _accepted_options()
    missing = [
        f"{rel}:{lineno}: {flag}"
        for rel, lineno, flag in _documented_flags()
        if flag not in accepted and flag not in _NON_ABT_FLAGS
    ]
    assert not missing, "CLI reference documents flags no abt command accepts:\n  " + "\n  ".join(missing)


def test_non_abt_exemptions_are_still_needed() -> None:
    documented = {flag for _, _, flag in _documented_flags()}
    stale = sorted(flag for flag in _NON_ABT_FLAGS if flag not in documented)
    assert not stale, f"remove exemptions no longer named in the docs: {stale}"
