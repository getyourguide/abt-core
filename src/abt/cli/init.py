"""``abt init`` — project scaffolding (defaults only; optional flags override)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast, get_args

import rich_click as click
import yaml

from abt.cli._ui import plain
from abt.commands.init import (
    INIT_TEMPLATE_CHOICES,
    SUPPORTED_PROVIDERS,
    InitOptions,
    init_project,
    load_profile_template,
)
from abt.commands.package_template import copy_package_agent_template
from abt.commands.provider_scaffold import ScaffoldKind, scaffold_provider
from abt.infra.extras import install_command, missing_provider_package
from abt.infra.terminal_style import echo_error, styled, use_color


def _default_provider_params(provider: str) -> dict[str, str]:
    """Fill ``profiles.yaml`` from the packaged profile template defaults (no prompts)."""
    template = load_profile_template(provider)
    prompts: dict = template.get("prompts", {})
    params: dict[str, str] = {}
    for field_name, meta in prompts.items():
        default = meta.get("default", "")
        params[field_name] = str(default)
    return params


def _provider_install_hint(provider: str) -> str:
    """A leading next step when the provider's package is not installed (``abt run`` would fail on it)."""
    # ``--provider bedrock`` writes a ``bedrock_converse:`` model id.
    model_provider = "bedrock_converse" if provider == "bedrock" else provider
    missing = missing_provider_package(model_provider)
    if missing is None:
        return ""
    return f"  First install the {provider} provider package (not installed yet):\n    {install_command(missing[1])}\n"


@click.command(
    "init",
    help="Scaffold a new abt project (or add missing files to an existing one).",
    epilog=(
        "Examples:\n\n"
        "  abt init --no-input\n\n"
        "  abt init my-agent --provider openai --no-input\n\n"
        "  abt init my-starter --template basic --no-input"
    ),
)
@click.argument("project_name", default=None, required=False)
@click.option(
    "--project-root",
    default=".",
    show_default=True,
    help="Parent directory for the new project folder (or '.' to scaffold in place).",
)
@click.option(
    "--provider",
    type=click.Choice(list(SUPPORTED_PROVIDERS), case_sensitive=False),
    default=None,
    help="Model provider for the generated profiles.yaml.",
)
@click.option("--profile", default=None, help="Profile key written to abt.yaml (default: project name).")
@click.option(
    "--template",
    type=click.Choice(list(INIT_TEMPLATE_CHOICES), case_sensitive=False),
    default="basic",
    show_default=True,
    help="basic: the smallest working project, an analyst and a reviewer. "
    "intermediate: reviewer/analyst, contracts, transformers, few-shots. "
    "advanced: Slack incident workflow (inline I/O, retrievers).",
)
@click.option("--with-tests/--no-tests", default=None, help="Include sample test suites (default: yes).")
@click.option(
    "--with-handlers/--no-handlers",
    "with_hooks",
    default=None,
    help="Include the handlers/ folder and a reviewer on_success example (intermediate template; default: no).",
)
@click.option(
    "--no-input",
    is_flag=True,
    default=False,
    help="Non-interactive: never prompt. If abt.yaml exists, only missing scaffold files are added unless --force.",
)
@click.option("--force", is_flag=True, default=False, help="Overwrite existing files without asking.")
@click.option(
    "--init-provider",
    type=click.Choice(get_args(ScaffoldKind)),
    default=None,
    help="Scaffold a stub under providers/ (my_source.py, my_exposure.py, or my_context.py).",
)
@click.option(
    "--from-package",
    "from_package",
    default=None,
    help="Copy an agent template from an installed package: pkg_id.template_name (requires abt deps).",
)
def _init_cmd(
    project_name: str | None,
    project_root: str,
    provider: str | None,
    profile: str | None,
    template: str,
    with_tests: bool | None,
    with_hooks: bool | None,
    no_input: bool,
    force: bool,
    init_provider: str | None,
    from_package: str | None,
) -> None:
    base = Path(project_root).resolve()

    if project_name is None:
        root = base
        project_name = root.name
    else:
        root = base / project_name

    abt_yaml = root / "abt.yaml"
    if abt_yaml.exists() and not force and not no_input:
        click.confirm(
            f"\nabt.yaml already exists at {abt_yaml}.\n"
            "Continue and only add missing files (existing files will be left untouched)?",
            default=False,
            abort=True,
        )

    if provider is None:
        provider = "anthropic"

    profile_key = profile or project_name

    if with_tests is None:
        with_tests = True
    if with_hooks is None:
        with_hooks = False

    provider_params = _default_provider_params(provider)
    template_key = template.strip().lower()

    options = InitOptions(
        project_name=project_name,
        profile_key=profile_key,
        provider=provider,
        with_tests=with_tests,
        force=force,
        template=template_key,
        provider_params=provider_params,
        with_hooks=with_hooks,
    )

    created_extra: list[Path] = []
    if init_provider:
        try:
            created_extra.append(scaffold_provider(root, cast(ScaffoldKind, init_provider), force=force))
        except FileExistsError as exc:
            echo_error(str(exc), use_c=use_color(sys.stderr))
            sys.exit(1)

    try:
        created = init_project(root, options)
    except (ValueError, RuntimeError, OSError, yaml.YAMLError) as exc:
        echo_error(str(exc), use_c=use_color(sys.stderr))
        sys.exit(1)

    created = created_extra + created

    if from_package:
        try:
            created.extend(copy_package_agent_template(root, from_package, force=force))
        except (OSError, ValueError) as exc:
            echo_error(str(exc), use_c=use_color(sys.stderr))
            sys.exit(1)

    if template_key in ("basic", "intermediate"):
        primary_agent = "reviewer"
        run_hint = (
            f'  3. abt run -s {primary_agent} -p "Review: revenue grew 40%, no citations." '
            f"--project-root {root} --dry-run   # then drop --dry-run\n"
            f"  4. abt doctor --project-root {root}   # optional static health checks\n"
        )
    else:
        primary_workflow = "incident_response"
        run_hint = (
            f"  3. abt graph {primary_workflow} --project-root {root}   # inspect topology\n"
            f"  4. See context/setup/prerequisites.md for Slack/Jira extras and credentials\n"
        )

    provider_hint = _provider_install_hint(provider)
    uc = use_color()
    if uc:
        plain("")
        plain(
            styled("✓ ", fg="green", bold=True, use_c=True)
            + styled(f"Project scaffolded at: {root}", bold=True, use_c=True)
        )
        for path in created:
            rel = path.relative_to(root)
            plain(styled(f"  + {rel}", dim=True, use_c=True))
        plain("")
        plain(styled("Next steps:", bold=True, use_c=True))
        plain(
            styled(
                f"{provider_hint}"
                f"  1. Set your LLM provider key (ANTHROPIC_API_KEY or OPENAI_API_KEY) and model_id in profiles.yaml.\n"
                f"  2. abt compile --project-root {root}   # verify the project\n"
                f"{run_hint}",
                dim=True,
                use_c=True,
            )
        )
    else:
        plain(f"\nProject scaffolded at: {root}")
        for path in created:
            rel = path.relative_to(root)
            plain(f"  + {rel}")

        plain(
            f"\nNext steps:\n"
            f"{provider_hint}"
            f"  1. Set your LLM provider key (ANTHROPIC_API_KEY or OPENAI_API_KEY) and model_id in profiles.yaml.\n"
            f"  2. abt compile --project-root {root}   # verify the project\n"
            f"{run_hint}"
        )
