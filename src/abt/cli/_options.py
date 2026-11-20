"""Reusable Click option decorators for CLI commands."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import rich_click as click

from abt.exceptions import DOCS_BASE_URL
from abt.template_vars import parse_template_vars

CONFIGURATION_DOCS_URL = f"{DOCS_BASE_URL}reference/configuration/"
PROJECT_ROOT_OPTION_HELP = "Path to the ABT project root (directory containing abt.yaml). Default: current directory."
WORKSPACE_OPTION_HELP = (
    "Workspace base; runtime writes under <workspace>/target/. "
    "Overrides default project root and AGENT_WORKSPACE_DIR for this command. "
    "Ignored when --stateless is set (stateless always uses a temp directory)."
)
PROFILES_DIR_OPTION_HELP = "Directory containing profiles.yaml (overrides default lookup next to the project)."
TARGET_OPTION_HELP = (
    "Named target key under the active profile in profiles.yaml (e.g. dev, prod). "
    "Also reads ABT_TARGET. If profiles.yaml has no matching target, falls back to "
    f"ABT_TARGET__<TARGET>__* env vars (see {CONFIGURATION_DOCS_URL})."
)


def final_response_options[F: Callable[..., object]](func: F) -> F:
    return click.option(
        "--final-response/--no-final-response",
        "-fr/ ",
        default=False,
        help="Print only the final agent response (and errors) in the terminal.",
    )(func)


def common_project_options[F: Callable[..., object]](func: F) -> F:
    func = click.option("--workspace", default=None, help=WORKSPACE_OPTION_HELP)(func)
    func = click.option("--profiles-dir", default=None, help=PROFILES_DIR_OPTION_HELP)(func)
    func = click.option("--target", default=None, envvar="ABT_TARGET", help=TARGET_OPTION_HELP)(func)
    func = click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)(func)
    return func


def quiet_option(*, help: str = "Suppress progress and informational lines; print only results and errors."):
    """``-q/--quiet``; the single declaration shared by every command that offers it."""
    return click.option("-q", "--quiet", is_flag=True, default=False, help=help)


def quiet_progress_options[F: Callable[..., object]](func: F) -> F:
    func = quiet_option(help="Suppress compile progress lines (agent output unchanged).")(func)
    func = click.option(
        "--no-progress",
        is_flag=True,
        default=False,
        help="Suppress progress UI; keep WARNING/ERROR logs on stderr.",
    )(func)
    return func


def manifest_file_option[F: Callable[..., object]](func: F) -> F:
    """Load a pre-compiled manifest.json directly and skip bootstrap entirely.

    Proves the manifest-as-source-of-truth contract: works in a directory that contains
    only ``manifest.json`` with no ``agents/``, ``prompts/``, or ``abt.yaml`` present.
    """
    return click.option(
        "--manifest",
        "manifest_file",
        default=None,
        metavar="PATH",
        help=(
            "Path to a pre-compiled manifest.json. Skips bootstrap and compile entirely. "
            "Enables CI artifact promotion and multi-env run-without-sources patterns."
        ),
    )(func)


def image_option[F: Callable[..., object]](func: F) -> F:
    """``--image PATH`` (repeatable) — attach local image/PDF files to the prompt."""
    return click.option(
        "--image",
        "image_paths",
        multiple=True,
        type=click.Path(exists=True, dir_okay=False, readable=True),
        help="Attach a local image or PDF file to the prompt (repeatable).",
    )(func)


def dry_run_option[F: Callable[..., object]](func: F) -> F:
    """Print resolved plan and exit without LLM calls or running tests/build actions."""
    return click.option(
        "--dry-run",
        is_flag=True,
        default=False,
        help="Resolve project and print what would run; no LLM calls or test execution.",
    )(func)


def template_vars_option[F: Callable[..., object]](func: F) -> F:
    """``--vars`` YAML/JSON dict for ``var()`` in templates (dbt-style)."""
    return click.option(
        "--vars",
        "vars_raw",
        default=None,
        help=(
            "YAML/JSON dict of template variables for {{ var('name') }}, e.g. "
            "'{ticket_id: DATA-123}'. Merged over vars.yaml and abt.yaml vars:; CLI wins on key clash."
        ),
    )(func)


def parse_cli_template_vars(raw: str | None) -> dict[str, Any]:
    try:
        return parse_template_vars(raw)
    except ValueError as exc:
        msg = str(exc)
        msg = msg.replace("Invalid YAML/JSON for template vars:", "Invalid YAML/JSON for --vars:")
        msg = msg.replace("Template vars must be", "--vars must be")
        raise click.BadParameter(msg) from exc


def mock_sources_option[F: Callable[..., object]](func: F) -> F:
    """``--mock-sources`` YAML/JSON dict mapping source name → mock payload text."""
    return click.option(
        "--mock-sources",
        "mock_sources_raw",
        default=None,
        help=(
            "YAML/JSON dict of per-source mock payloads, e.g. "
            '\'{slack_thread: "stub body", pagerduty: "other"}\'. '
            "Only named sources are stubbed; others fetch normally."
        ),
    )(func)


def parse_cli_mock_sources(raw: str | None) -> dict[str, str]:
    from abt.commands.dispatch_flags import parse_mock_sources

    try:
        return parse_mock_sources(raw)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def mock_source_option[F: Callable[..., object]](func: F) -> F:
    """``--mock-source NAME=VALUE`` (repeatable) — merges with ``--mock-sources``.

    A friendlier alternative to hand-writing YAML/JSON for the common case of stubbing one
    or two sources: ``--mock-source slack_thread="stub body" --mock-source pagerduty=other``.
    """
    return click.option(
        "--mock-source",
        "mock_source_pairs",
        multiple=True,
        metavar="NAME=VALUE",
        help="Stub one source's payload (repeatable). Merges with --mock-sources (this wins on overlap).",
    )(func)


def parse_cli_mock_source_pairs(pairs: tuple[str, ...]) -> dict[str, str]:
    """Parse repeated ``NAME=VALUE`` --mock-source pairs into a dict."""
    out: dict[str, str] = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep:
            raise click.BadParameter(f"--mock-source must be NAME=VALUE, got {pair!r}")
        name = name.strip()
        if not name:
            raise click.BadParameter(f"--mock-source name must be non-empty, got {pair!r}")
        out[name] = value
    return out


def merge_cli_mock_sources(mock_sources_raw: str | None, mock_source_pairs: tuple[str, ...]) -> dict[str, str] | None:
    """Combine ``--mock-sources`` (blob) and repeatable ``--mock-source NAME=VALUE``.

    The repeatable, single-source flag wins on a name collision (it's the more specific,
    more recently-typed override at the command line).
    """
    merged = {**parse_cli_mock_sources(mock_sources_raw), **parse_cli_mock_source_pairs(mock_source_pairs)}
    return merged or None


def dispatch_skip_options[F: Callable[..., object]](func: F) -> F:
    """Dispatch skip flags (sources, exposures, transformers, retrievers)."""
    func = click.option(
        "--skip-sources",
        is_flag=True,
        default=False,
        help="Disable source fetching; sources receive empty payloads.",
    )(func)
    func = click.option(
        "--skip-exposures",
        is_flag=True,
        default=False,
        help="Skip exposure dispatch and agent/run lifecycle handlers; result prints to terminal only.",
    )(func)
    func = click.option(
        "--skip-transformers",
        is_flag=True,
        default=False,
        help="Skip post-agent transformers for this invocation.",
    )(func)
    func = click.option(
        "--skip-retrievers",
        is_flag=True,
        default=False,
        help="Skip retriever enrichment on the final agent turn.",
    )(func)
    return func


def checkpoint_options[F: Callable[..., object]](func: F) -> F:
    """Add ``--checkpoint-backend``, ``--thread-id``, and ``--ephemeral`` to a command."""
    func = click.option(
        "--checkpoint-backend",
        "checkpoint_backend",
        default=None,
        metavar="NAME",
        help=(
            "Checkpoint backend to use for this run (memory | sqlite | bedrock_agentcore | dynamodb | plugin). "
            "Overrides abt.yaml, agent frontmatter, and ABT_CHECKPOINT_BACKEND."
        ),
    )(func)
    func = click.option(
        "--thread-id",
        "checkpoint_thread_id",
        default=None,
        metavar="ID",
        help=(
            "Explicit conversation thread_id for checkpointing. "
            "Overrides source-derived keys and abt.yaml thread_id. "
            "Required with a persistent backend when the source has no thread_key (`abt chat` generates one)."
        ),
    )(func)
    func = click.option(
        "--ephemeral",
        "checkpoint_ephemeral",
        is_flag=True,
        default=False,
        help=(
            "Force memory (ephemeral) checkpoint for this run, ignoring project config. "
            "State is not persisted across runs."
        ),
    )(func)
    return func
