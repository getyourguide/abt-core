"""CLI-style argument parsing for :class:`~abt.runner.core.AbtRunner`.

The invocation surface (flags, kwargs, coercion, per-command validity) is
declared once in :mod:`abt.runner.option_spec`; this module holds the typed
:class:`RunnerInvokeOptions` container and the parse/merge orchestration.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from abt.profiles.models import ProfileTarget
from abt.runner.option_spec import (
    INVOKE_KWARG_NAMES,
    add_spec_arguments,
    apply_invoke_kwargs,
    parsed_spec_values,
    validate_command_options,
)
from abt.template_vars import parse_template_vars

KNOWN_COMMANDS = frozenset({"compile", "run", "test", "list", "doctor", "dispatch", "deps"})

type RunnerCommand = Literal["compile", "list", "run", "test", "doctor", "dispatch", "deps"]


@dataclass
class RunnerInvokeOptions:
    """Parsed CLI-style args + kwargs for one runner invocation.

    Every field except ``command`` has a matching
    :class:`~abt.runner.option_spec.OptionSpec` row — ``cli_vars`` under its
    public ``vars`` kwarg name (enforced by ``tests/unit/test_option_specs.py``).
    """

    command: RunnerCommand
    project_root: str = "."
    workspace: str | None = None
    target: str | None = None
    profiles_dir: str | None = None
    select: str | None = None
    only_agent: str | None = None
    prompt: str = ""
    vars_raw: str | None = None
    cli_vars: dict[str, object] | None = field(default=None)
    no_manifest: bool = False
    fail_fast: bool = False
    by_tags: bool = False
    context_file: str | None = None
    debug: bool | None = None
    final_response: bool = False
    show_llm_output: bool = True
    lazy: bool | None = None
    deep: bool = False
    filter_tag: str | None = None
    filter_agent: str | None = None
    profile: dict[str, Any] | ProfileTarget | None = field(default=None)
    dry_run: bool = False
    skip_sources: bool = False
    skip_exposures: bool = False
    skip_transformers: bool = False
    skip_retrievers: bool = False
    exposure_plan: bool = False
    mock_sources: dict[str, str] | None = None
    mock_sources_raw: str | None = None
    expose_raw: str | None = None
    test_name: str | None = None
    clean: bool = False
    upgrade: bool = False
    stateless: bool = False
    artifact_dir: str | None = None
    checkpoint_backend: str | None = None
    checkpoint_thread_id: str | None = None
    checkpoint_ephemeral: bool = False
    bypass_approvals: str | None = None
    approval_thread_id: str | None = None
    auto_approve_tools: bool = False
    fail_on_handler_error: bool | None = None
    quiet: bool = False
    no_progress: bool = False
    live_compile: bool | None = None
    no_partial_parse: bool = False
    #: Write the active profile's ``env:`` entries to ``os.environ`` (interactive
    #: CLI behavior). Programmatic callers default to ``False`` — use
    #: :func:`~abt.runtime_context.get_profile` for credentials instead.
    publish_profile_env: bool = False
    #: Treat ``prompt`` as literal text, never a ``prompts/**`` key (``--auto`` routing).
    prompt_as_literal: bool = False
    #: Image attachments for multimodal prompts (``--image``).
    images: list | None = None
    #: Programmatic :class:`~abt.contracts.sinks.RunOutputSink` (kwarg-only; ``None`` = default sink).
    output_sink: Any = None


_GUARDRAIL_CLI_KWARGS = frozenset(
    {
        "graceful_timeout_seconds",
        "hard_timeout_seconds",
        "max_model_calls",
        "max_total_tokens",
    }
)

_GUARDRAIL_CLI_ARGS = frozenset(
    {
        "--graceful-timeout",
        "--hard-timeout",
        "--max-total-tokens",
        "--max-model-calls",
        "--mock-source",
    }
)


def _reject_guardrail_cli_kwargs(kwargs: dict[str, Any]) -> None:
    found = sorted(k for k in kwargs if k in _GUARDRAIL_CLI_KWARGS)
    if found:
        raise ValueError(
            f"Guardrail overrides {found} are config-only. "
            "Set them in agent frontmatter, abt.yaml config:, or environment variables."
        )


def _reject_guardrail_cli_args(args: list[str]) -> None:
    for arg in args:
        base = arg.split("=", 1)[0]
        if base in _GUARDRAIL_CLI_ARGS:
            raise ValueError(
                f"{base} is not supported. Guardrails are config-only — "
                "use agent frontmatter, abt.yaml config:, or env (see `abt config show --agent NAME`)."
            )


def _validate_cross_field_options(opts: RunnerInvokeOptions) -> None:
    """Constraints spanning more than one option (single-option validity is spec-driven)."""
    if opts.command == "test" and opts.only_agent and opts.select:
        raise ValueError("Cannot use both --only-agent and -s/--select.")
    if opts.command == "test" and opts.test_name and opts.only_agent:
        raise ValueError("Cannot use both --only-agent and -n/--name for 'test'.")
    if opts.command in ("run", "dispatch") and not (opts.select or "").strip():
        raise ValueError(f"{opts.command} requires -s/--select (same as the abt CLI's `abt {opts.command} -s NAME`).")


def _runner_cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    p.add_argument("command", choices=sorted(KNOWN_COMMANDS))
    # --lazy/--no-lazy is the one pair that must detect "both given" (tri-state
    # with an explicit conflict error), so it stays outside the spec table.
    p.add_argument("--lazy", dest="lazy_cli", action="store_true", default=False)
    p.add_argument("--no-lazy", dest="no_lazy_cli", action="store_true", default=False)
    add_spec_arguments(p)
    return p


def parse_runner_cli_args(
    args: list[str],
    kwargs: dict[str, Any],
    *,
    default_project_root: str = ".",
) -> RunnerInvokeOptions:
    """Parse ``args`` like ``sys.argv[1:]`` plus optional Python *kwargs* overrides (kwargs win)."""
    if not args:
        raise ValueError("At least one argument is required (the abt command name).")
    _reject_guardrail_cli_args(args)
    if kwargs:
        _reject_guardrail_cli_kwargs(kwargs)
        unknown = set(kwargs) - INVOKE_KWARG_NAMES
        if unknown:
            raise ValueError(f"Unknown AbtRunner.invoke kwargs: {sorted(unknown)!r}")

    parser = _runner_cli_parser()
    normalized = ["--final-response" if a == "-fr" else a for a in args]
    try:
        ns = parser.parse_args(normalized)
    except argparse.ArgumentError as exc:
        err = str(exc)
        if "invalid choice" in err and "command" in err:
            raise ValueError(
                f"Unknown abt command {normalized[0]!r}. Expected one of {sorted(KNOWN_COMMANDS)}."
            ) from exc
        raise ValueError(err) from exc

    if ns.lazy_cli and ns.no_lazy_cli:
        raise ValueError("Cannot use both --lazy and --no-lazy")

    values = parsed_spec_values(ns)
    values["lazy"] = True if ns.lazy_cli else (False if ns.no_lazy_cli else None)
    values["project_root"] = values["project_root"] or default_project_root
    opts = RunnerInvokeOptions(command=cast(RunnerCommand, ns.command), **values)

    apply_invoke_kwargs(opts, kwargs)
    if not opts.project_root:
        opts.project_root = default_project_root

    merged_cli: dict[str, object] = {}
    if opts.vars_raw:
        merged_cli.update(parse_template_vars(opts.vars_raw))
    if opts.cli_vars:
        merged_cli.update(opts.cli_vars)
    opts.cli_vars = merged_cli if merged_cli else None

    if opts.mock_sources_raw and "mock_sources" not in kwargs:
        from abt.commands.dispatch_flags import parse_mock_sources

        opts.mock_sources = parse_mock_sources(opts.mock_sources_raw) or None
    if opts.mock_sources is not None and not opts.mock_sources:
        opts.mock_sources = None

    from abt.commands.flags import (
        COMMANDS_WITH_FLAGS,
        apply_invocation_flags_to_runner_opts,
        cli_overrides_from_runner_opts,
        resolve_invocation_flags,
    )
    from abt.exceptions import AbtError

    if opts.command in COMMANDS_WITH_FLAGS:
        try:
            flags = resolve_invocation_flags(
                project_root=opts.project_root,
                command=opts.command,
                cli=cli_overrides_from_runner_opts(opts),
            )
            apply_invocation_flags_to_runner_opts(opts, flags)
        except AbtError as exc:
            raise ValueError(str(exc)) from exc

    _validate_cross_field_options(opts)
    validate_command_options(opts)

    return opts


__all__ = ["KNOWN_COMMANDS", "RunnerCommand", "RunnerInvokeOptions", "parse_runner_cli_args"]
