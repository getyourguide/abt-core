"""``abt deps`` — install declared packages from ``abt_packages.yml``."""

from __future__ import annotations

import sys
from pathlib import Path

import rich_click as click

from abt.cli._ui import plain
from abt.infra.terminal_style import echo_error, styled, use_color
from abt.packages.install import install_declared_packages


def _deps_run(project_root: str, clean: bool, upgrade: bool) -> None:
    root = Path(project_root).resolve()
    uc = use_color()

    def _on_progress(label: str, status: str) -> None:
        if uc:
            plain(styled(f"  [{status}] ", dim=True, use_c=True) + label)
        else:
            plain(f"  [{status}] {label}")

    try:
        paths = install_declared_packages(root, clean=clean, upgrade=upgrade, on_progress=_on_progress)
    except NotImplementedError as exc:
        echo_error(str(exc), use_c=use_color(sys.stderr))
        raise SystemExit(2) from exc
    except (OSError, ValueError) as exc:
        echo_error(str(exc), use_c=use_color(sys.stderr))
        raise SystemExit(1) from exc
    if uc:
        plain(styled("Installed:", bold=True, use_c=True))
    else:
        plain("Installed:")
    if not paths:
        plain("  (no packages declared in abt_packages.yml)")
    for p in paths:
        try:
            rel = p.relative_to(root)
        except ValueError:
            rel = p
        plain(f"  {rel}")
    if (root / "abt_packages.lock.yml").is_file():
        plain("Resolved revisions pinned in abt_packages.lock.yml")


@click.command(
    "deps",
    help="Install packages from abt_packages.yml into .abt_packages/ (git clone or local symlink).",
)
@click.option("--project-root", default=".", show_default=True, help="Project root containing abt_packages.yml.")
@click.option(
    "--clean",
    is_flag=True,
    default=False,
    help="Remove .abt_packages/ before installing.",
)
@click.option(
    "--upgrade",
    is_flag=True,
    default=False,
    help="Ignore abt_packages.lock.yml and re-resolve every revision (e.g. latest commit on `revision: main`).",
)
def _deps_cmd(project_root: str, clean: bool, upgrade: bool) -> None:
    _deps_run(project_root, clean, upgrade)
