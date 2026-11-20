"""Single source of truth for the runner invocation surface.

Every :class:`~abt.runner.cli_args.RunnerInvokeOptions` field except the
``command`` positional is declared exactly once in :data:`OPTION_SPECS`
(``cli_vars`` under its public ``vars`` kwarg name). The table drives:

- the argparse parser used by ``AbtRunner.invoke([...])`` CLI-style args,
- the accepted ``invoke(**kwargs)`` names (:data:`INVOKE_KWARG_NAMES`),
- kwarg coercion (:meth:`OptionSpec.coerce_value`),
- per-command validation (:func:`validate_command_options`).

Adding a flag = one row here + one typed field on ``RunnerInvokeOptions``
(+ a Click option in ``abt.cli`` if user-facing). A static test
(``tests/unit/test_option_specs.py``) keeps the three in sync — there is no
runtime parity machinery.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

# Canonical order for generated error messages (matches CLI docs ordering).
_COMMAND_ORDER = ("compile", "list", "run", "test", "doctor", "dispatch", "deps")

OptionKind = Literal["flag", "tristate", "str", "custom"]


def _strip_or_none(raw: Any) -> str | None:
    if raw is None:
        return None
    stripped = str(raw).strip()
    return stripped or None


def _coerce_vars(raw: Any) -> dict[str, object] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise TypeError("kwargs 'vars' must be a dict[str, object] or None")
    return dict(raw)


def _coerce_mock_sources(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    from abt.commands.dispatch_flags import parse_mock_sources_dict

    if not isinstance(raw, dict):
        raise TypeError("mock_sources must be a dict[str, str] or None")
    return parse_mock_sources_dict(raw)


def _coerce_images(raw: Any) -> list[Any] | None:
    """Identity coercion: keep ``ImageAttachment`` objects as-is.

    Without this, ``OptionSpec.coerce_value`` falls through to its ``str``
    branch and stringifies the list (e.g. ``"[ImageAttachment(...)]"``).
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise TypeError("kwargs 'images' must be a list[ImageAttachment] or None")
    return raw


def _coerce_bypass_approvals(raw: Any) -> str | None:
    if raw is None:
        return None
    if str(raw) not in {"approve", "deny"}:
        raise ValueError("bypass_approvals must be 'approve', 'deny', or None")
    return str(raw)


def validate_profile_arg(profile: Any, *, label: str) -> None:
    from abt.profiles.models import ProfileTarget

    if profile is not None and not isinstance(profile, (dict, ProfileTarget)):
        raise TypeError(f"{label} must be a dict, ProfileTarget, or None")


def _coerce_profile(raw: Any) -> Any:
    validate_profile_arg(raw, label="kwargs 'profile'")
    return raw


@dataclass(frozen=True, slots=True)
class OptionSpec:
    """One runner invocation option: CLI flags, kwarg names, coercion, validity."""

    #: RunnerInvokeOptions field name (also the default invoke kwarg name).
    name: str
    #: argparse flags; empty = kwarg-only.
    flags: tuple[str, ...] = ()
    kind: OptionKind = "str"
    #: Value when the option is not given (also the "unset" sentinel for validation).
    default: Any = None
    #: Negative CLI flags for tri-state pairs (store ``False``).
    neg_flags: tuple[str, ...] = ()
    choices: tuple[str, ...] | None = None
    #: invoke kwarg name when it differs from ``name`` (e.g. ``vars`` → ``cli_vars``).
    kwarg: str | None = None
    #: Alternate kwarg names; applied only when the primary kwarg is absent and the alias is not None.
    aliases: tuple[str, ...] = ()
    #: Commands where a non-default value is valid; ``None`` = all commands.
    commands: frozenset[str] | None = None
    #: Override for the generated "only supported for" message.
    only_msg: str | None = None
    #: Coercion override applied to both argparse and kwarg values.
    coerce: Callable[[Any], Any] | None = None

    def coerce_value(self, raw: Any) -> Any:
        if self.coerce is not None:
            value = self.coerce(raw)
        elif self.kind == "flag":
            value = bool(raw)
        elif self.kind == "tristate":
            value = None if raw is None else bool(raw)
        else:  # str
            value = None if raw is None else str(raw)
        return self.default if value is None else value

    @property
    def label(self) -> str:
        return "/".join((*self.flags, *self.neg_flags)) if self.flags else self.name

    def usage_message(self) -> str:
        if self.only_msg:
            return self.only_msg
        cmds = sorted(self.commands or (), key=_COMMAND_ORDER.index)
        quoted = [f"'{c}'" for c in cmds]
        if len(quoted) == 1:
            listed = quoted[0]
        elif len(quoted) == 2:
            listed = f"{quoted[0]} and {quoted[1]}"
        else:
            listed = f"{', '.join(quoted[:-1])}, and {quoted[-1]}"
        return f"{self.label} is only supported for {listed}."


_RUN_DISPATCH = frozenset({"run", "dispatch"})
_DISPATCH = frozenset({"dispatch"})

OPTION_SPECS: tuple[OptionSpec, ...] = (
    OptionSpec("project_root", ("--project-root",)),
    OptionSpec("workspace", ("--workspace",), commands=frozenset({"run", "test", "doctor", "dispatch", "deps"})),
    OptionSpec("target", ("--target",)),
    OptionSpec("profiles_dir", ("--profiles-dir",)),
    OptionSpec("select", ("-s", "--select")),
    OptionSpec(
        "only_agent",
        ("--only-agent",),
        coerce=_strip_or_none,
        commands=frozenset({"test"}),
        only_msg="--only-agent is only supported for 'test'.",
    ),
    OptionSpec("prompt", ("-p", "--prompt"), default="", commands=_RUN_DISPATCH),
    OptionSpec("test_name", ("-n", "--name"), coerce=_strip_or_none, commands=frozenset({"test"})),
    OptionSpec("vars_raw", ("--vars",)),
    OptionSpec("cli_vars", kind="custom", kwarg="vars", coerce=_coerce_vars),
    OptionSpec(
        "context_file",
        ("--context",),
        commands=_RUN_DISPATCH,
        only_msg="--context is only supported for 'run' and 'dispatch'.",
    ),
    OptionSpec("no_manifest", ("--no-manifest",), kind="flag", default=False, commands=frozenset({"compile"})),
    OptionSpec("fail_fast", ("--fail-fast",), kind="flag", default=False, commands=frozenset({"test"})),
    OptionSpec(
        "by_tags",
        ("--tags",),
        kind="flag",
        default=False,
        commands=frozenset({"list"}),
        only_msg="--tags is only supported for 'list'.",
    ),
    OptionSpec("debug", ("--debug",), kind="tristate"),
    OptionSpec("final_response", ("--final-response",), kind="flag", default=False),
    OptionSpec(
        "show_llm_output",
        ("--show-llm-output",),
        neg_flags=("--no-show-llm-output",),
        kind="tristate",
        default=True,
        commands=_RUN_DISPATCH,
    ),
    OptionSpec("lazy", kind="tristate"),  # CLI --lazy/--no-lazy parsed specially (pair conflict check)
    OptionSpec("deep", ("--deep",), kind="flag", default=False, commands=frozenset({"doctor"})),
    OptionSpec("filter_tag", ("--tag",), commands=frozenset({"doctor"})),
    OptionSpec(
        "filter_agent",
        ("--agent",),
        commands=frozenset({"list"}),
        only_msg="--agent is only supported for 'list'.",
    ),
    OptionSpec("profile", kind="custom", coerce=_coerce_profile),
    OptionSpec(
        "dry_run",
        ("--dry-run",),
        kind="flag",
        default=False,
        commands=frozenset({"run", "test"}),
    ),
    OptionSpec("skip_sources", ("--skip-sources",), kind="flag", default=False, commands=_DISPATCH),
    OptionSpec("skip_exposures", ("--skip-exposures",), kind="flag", default=False, commands=_DISPATCH),
    OptionSpec("skip_transformers", ("--skip-transformers",), kind="flag", default=False, commands=_DISPATCH),
    OptionSpec("skip_retrievers", ("--skip-retrievers",), kind="flag", default=False, commands=_DISPATCH),
    OptionSpec(
        "exposure_plan",
        ("--exposure-plan",),
        kind="flag",
        default=False,
        commands=_DISPATCH,
        only_msg="--exposure-plan is only supported for 'dispatch'.",
    ),
    OptionSpec(
        "mock_sources",
        kind="custom",
        coerce=_coerce_mock_sources,
        commands=_RUN_DISPATCH,
        only_msg="--mock-sources/--mock-source is only supported for 'run' and 'dispatch'.",
    ),
    OptionSpec(
        "mock_sources_raw",
        ("--mock-sources",),
        commands=_RUN_DISPATCH,
        only_msg="--mock-sources is only supported for 'run' and 'dispatch'.",
    ),
    OptionSpec("expose_raw", ("--expose",), commands=_DISPATCH),
    OptionSpec("clean", ("--clean",), kind="flag", default=False, commands=frozenset({"deps"})),
    OptionSpec("upgrade", ("--upgrade",), kind="flag", default=False, commands=frozenset({"deps"})),
    OptionSpec(
        "stateless",
        ("--stateless",),
        kind="flag",
        default=False,
        commands=frozenset({"compile", "run", "dispatch"}),
    ),
    OptionSpec("artifact_dir", ("--artifact-dir",)),  # compile rejection lives in abt.commands.flags
    OptionSpec("checkpoint_backend", ("--checkpoint-backend",)),
    OptionSpec(
        "checkpoint_thread_id",
        ("--thread-id",),
        commands=frozenset({"run", "dispatch"}),
        only_msg="--thread-id is only supported for 'run' and 'dispatch'.",
    ),
    OptionSpec("checkpoint_ephemeral", ("--ephemeral",), kind="flag", default=False),
    OptionSpec(
        "bypass_approvals",
        ("--bypass-approvals",),
        choices=("approve", "deny"),
        coerce=_coerce_bypass_approvals,
        commands=_DISPATCH,
    ),
    OptionSpec("approval_thread_id", ("--approval-thread-id",), commands=_DISPATCH),
    OptionSpec("auto_approve_tools", ("-y", "--yes"), kind="flag", default=False, commands=frozenset({"run"})),
    OptionSpec(
        "fail_on_handler_error",
        ("--fail-on-handler-error",),
        neg_flags=("--no-fail-on-handler-error",),
        kind="tristate",
        commands=frozenset({"run"}),
        only_msg="--fail-on-handler-error is only supported for 'run'.",
    ),
    OptionSpec("quiet", ("--quiet",), kind="flag", default=False, commands=frozenset({"run", "test", "dispatch"})),
    OptionSpec(
        "no_progress",
        ("--no-progress",),
        kind="flag",
        default=False,
        commands=frozenset({"run", "test", "dispatch"}),
    ),
    OptionSpec("live_compile", ("--live",), kind="tristate", neg_flags=("--no-live",)),
    OptionSpec("no_partial_parse", ("--no-partial-parse",), kind="flag", default=False),
    OptionSpec("publish_profile_env", kind="flag", default=False),
    OptionSpec("prompt_as_literal", kind="flag", default=False, commands=frozenset({"run"})),
    OptionSpec("images", kind="custom", coerce=_coerce_images, commands=frozenset({"run", "dispatch"})),
    OptionSpec("output_sink", kind="custom", coerce=lambda raw: raw, commands=_RUN_DISPATCH),
)

#: All names accepted by ``AbtRunner.invoke(**kwargs)``.
INVOKE_KWARG_NAMES: frozenset[str] = frozenset(
    name for spec in OPTION_SPECS for name in ((spec.kwarg or spec.name), *spec.aliases)
)


def add_spec_arguments(parser: argparse.ArgumentParser) -> None:
    """Register every CLI-eligible spec on *parser* (kwarg-only specs are skipped)."""
    for spec in OPTION_SPECS:
        if not spec.flags:
            continue
        if spec.kind == "flag":
            parser.add_argument(*spec.flags, dest=spec.name, action="store_true", default=False)
        elif spec.kind == "tristate":
            parser.add_argument(*spec.flags, dest=spec.name, action="store_const", const=True, default=None)
            if spec.neg_flags:
                parser.add_argument(*spec.neg_flags, dest=spec.name, action="store_const", const=False)
        elif spec.choices:
            parser.add_argument(*spec.flags, dest=spec.name, choices=list(spec.choices), default=None)
        else:
            parser.add_argument(*spec.flags, dest=spec.name, default=None)


def parsed_spec_values(ns: argparse.Namespace) -> dict[str, Any]:
    """Coerced ``{field: value}`` for every CLI-eligible spec from a parsed namespace."""
    return {spec.name: spec.coerce_value(getattr(ns, spec.name)) for spec in OPTION_SPECS if spec.flags}


def apply_invoke_kwargs(opts: Any, kwargs: dict[str, Any]) -> None:
    """Overlay invoke kwargs onto *opts* (kwargs win over parsed CLI args)."""
    for spec in OPTION_SPECS:
        primary = spec.kwarg or spec.name
        if primary in kwargs:
            setattr(opts, spec.name, spec.coerce_value(kwargs[primary]))
            continue
        for alias in spec.aliases:
            if alias in kwargs and kwargs[alias] is not None:
                setattr(opts, spec.name, spec.coerce_value(kwargs[alias]))
                break


def validate_command_options(opts: Any) -> None:
    """Reject options set to a non-default value for a command that does not support them."""
    command = str(opts.command)
    for spec in OPTION_SPECS:
        if spec.commands is None or command in spec.commands:
            continue
        value = getattr(opts, spec.name, spec.default)
        if value is None or value == spec.default:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        raise ValueError(spec.usage_message())


__all__ = [
    "INVOKE_KWARG_NAMES",
    "OPTION_SPECS",
    "OptionSpec",
    "add_spec_arguments",
    "apply_invoke_kwargs",
    "parsed_spec_values",
    "validate_command_options",
    "validate_profile_arg",
]
