"""The ``--vars`` examples the advanced scaffold writes must parse the way ``abt --vars`` parses them."""

from __future__ import annotations

import re
from pathlib import Path

from abt.cli._options import parse_cli_template_vars
from abt.commands.init import InitOptions, init_project
from abt.commands.init_templates import INIT_TEMPLATE_ADVANCED

# A single-quoted shell word cannot contain a single quote, so this captures the exact argument.
_VARS_ARG = re.compile(r"--vars '([^']*)'")


def _scaffold(root: Path) -> None:
    init_project(
        root,
        InitOptions(
            project_name="adv",
            profile_key="adv",
            provider="anthropic",
            with_tests=False,
            force=False,
            template=INIT_TEMPLATE_ADVANCED,
        ),
    )


def test_advanced_scaffold_vars_examples_parse(tmp_path: Path) -> None:
    _scaffold(tmp_path)
    examples = [
        (path.relative_to(tmp_path), raw)
        for path in sorted(tmp_path.rglob("*"))
        if path.is_file()
        for raw in _VARS_ARG.findall(path.read_text(encoding="utf-8"))
    ]
    assert examples, "expected --vars examples in the advanced scaffold"
    for rel, raw in examples:
        assert parse_cli_template_vars(raw), f"{rel}: --vars {raw!r} parsed to an empty mapping"


def test_advanced_dispatch_example_keeps_slack_ids_as_strings(tmp_path: Path) -> None:
    """A bare ``thread_ts`` would load as a float and drop trailing zeros of a Slack timestamp."""
    _scaffold(tmp_path)
    prereq = (tmp_path / "context" / "setup" / "prerequisites.md").read_text(encoding="utf-8")
    dispatch_line = next(line for line in prereq.splitlines() if line.startswith("abt dispatch") and "--vars" in line)
    match = _VARS_ARG.search(dispatch_line)
    assert match is not None, dispatch_line
    assert parse_cli_template_vars(match.group(1)) == {"channel_id": "C01234567", "thread_ts": "1234567890.123456"}
