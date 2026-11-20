"""``--help`` text is shown verbatim, so RST markup and internal tracker codes must not leak into it."""

from __future__ import annotations

import re
from collections.abc import Iterator

import rich_click as click
from click.testing import CliRunner

from abt.cli import _cli


def _command_paths(cmd: click.Command, path: tuple[str, ...] = ()) -> Iterator[tuple[str, ...]]:
    yield path
    if isinstance(cmd, click.Group):
        ctx = click.Context(cmd, info_name=path[-1] if path else "abt")
        for name in cmd.list_commands(ctx):
            sub = cmd.get_command(ctx, name)
            if sub is not None:
                yield from _command_paths(sub, (*path, name))


def _help(path: tuple[str, ...]) -> str:
    result = CliRunner().invoke(_cli, [*path, "--help"])
    assert result.exit_code == 0, (path, result.output)
    # rich-click forces colour when GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set; the escape codes then
    # split words and URLs mid-string.
    return re.sub(r"\x1b\[[0-9;]*m", "", result.output)


def test_help_has_no_rst_double_backticks_or_tracker_codes() -> None:
    offenders = []
    for path in _command_paths(_cli):
        text = _help(path)
        if "``" in text or re.search(r"\(F\d+\)|, F\d+\)", text):
            offenders.append(" ".join(("abt", *path)))
    assert not offenders, f"help text leaks markup or internal codes: {offenders}"


def test_help_points_to_published_docs_not_repo_paths() -> None:
    # A pip install has no docs/ directory, so a repo-relative path in --help leads nowhere.
    # The lookbehind skips workspace output paths such as ``target/docs/index.html``.
    offenders = [" ".join(("abt", *p)) for p in _command_paths(_cli) if re.search(r"(?<![\w/])docs/[\w.-]+", _help(p))]
    assert not offenders, f"help text cites repo paths instead of the published docs URL: {offenders}"


def test_target_help_links_the_published_configuration_page() -> None:
    # Literal on purpose: pins the published URL, so changing the constant's value to a dead link fails here.
    url = "https://getyourguide.github.io/abt-core/reference/configuration/"
    targeted = []
    for path in _command_paths(_cli):
        text = _help(path)
        if "ABT_TARGET__" in text:
            targeted.append(path)
            # The URL is folded across lines (and table borders) at the default width; whitespace carries no meaning in it.
            unwrapped = re.sub(r"[\s\u2502]+", "", text)
            assert url in unwrapped, f"abt {' '.join(path)} --help does not link {url}"
    assert targeted, "no command documents the ABT_TARGET__<TARGET>__* fallback"


def _param_help(path: tuple[str, ...], name: str) -> str:
    cmd = _cli.get_command(click.Context(_cli), path[0])
    assert cmd is not None
    param = next(p for p in cmd.params if p.name == name)
    return param.help or ""


def test_list_agent_help_describes_the_wiring_it_prints() -> None:
    assert "downstream consumers" in _param_help(("list",), "filter_agent")


def test_chat_checkpoint_backend_help_lists_every_builtin_backend() -> None:
    help_text = _param_help(("chat",), "checkpoint_backend")
    for backend in ("memory", "sqlite", "bedrock_agentcore", "dynamodb"):
        assert backend in help_text
