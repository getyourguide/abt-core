"""CLI command: abt publish."""

from __future__ import annotations

import rich_click as click

from abt.cli._options import common_project_options
from abt.cli._ui import error, plain
from abt.exceptions import AbtError
from abt.log import get_logger

logger = get_logger(__name__)


@click.command("publish", short_help="Publish compiled manifest to configured targets.")
@common_project_options
@click.option(
    "--local",
    "local_only",
    is_flag=True,
    default=False,
    help=(
        "Publish to ~/.abt/published/<project>/; needs no `publish:` section, but at least one `access: public` agent."
    ),
)
@click.option("--dry-run", is_flag=True, default=False, help="Show what would be published without writing.")
@click.option("--version", "version_override", default=None, help="Override publish version (semver or 'auto').")
def _publish_cmd(
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
    local_only: bool,
    dry_run: bool,
    version_override: str | None,
) -> None:
    """Publish the compiled manifest to remote targets for cross-project consumption via loom."""
    from abt.commands.publish import publish_project

    try:
        result = publish_project(
            project_root,
            target=target,
            profiles_dir=profiles_dir,
            local_only=local_only,
            dry_run=dry_run,
            version_override=version_override,
        )
    except AbtError as exc:
        error(exc.message)
        if exc.hint:
            plain(f"  Hint: {exc.hint}")
        raise SystemExit(exc.exit_code) from exc

    if dry_run:
        plain(f"[dry-run] Would publish {result.agents_published} public agent(s).")
        for t in result.targets_written:
            plain(f"  {t}")
    else:
        plain(f"Published {result.agents_published} public agent(s) to {len(result.targets_written)} target(s).")
        for t in result.targets_written:
            plain(f"  -> {t}")
        if result.version:
            plain(f"  Version: {result.version}")
