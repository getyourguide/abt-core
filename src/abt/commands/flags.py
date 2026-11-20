"""Single choke point for project ``flags:`` merge (CLI > env > yaml > defaults)."""

from __future__ import annotations

import difflib
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from abt.contracts.flags import (
    FlagSpec,
    InvocationFlags,
    ProjectFlags,
    activate_invocation_flags,
    get_invocation_flags,
    reset_invocation_flags,
)
from abt.exceptions import AbtError
from abt.infra.env import effective_lazy_context, env_flag_value, partial_parse_cache_enabled
from abt.log import get_logger
from abt.project import _coerce_yaml_bool, _load_abt_yaml
from abt.project_root import require_project_root

logger = get_logger(__name__)

# read_project_flags runs several times per invocation (including before CLI logging is configured), so SDK
# callers get the diagnostic once per project instead of once per read.
_unknown_flags_logged: set[tuple[str, str]] = set()

_COMPILE_COMMANDS = frozenset({"run", "dispatch", "compile", "test", "doctor", "discover", "docs"})
_DEBUG_COMMANDS = _COMPILE_COMMANDS | frozenset({"list"})

FLAG_REGISTRY: tuple[FlagSpec, ...] = (
    FlagSpec(
        name="stateless",
        type="bool",
        default=False,
        env_var="ABT_STATELESS",
        cli_flag="--stateless",
        cli_kwarg="stateless",
        commands=frozenset({"run", "dispatch", "compile", "docs"}),  # subset: excludes test/doctor/discover
    ),
    FlagSpec(
        name="artifact_dir",
        type="path",
        default=None,
        env_var="ABT_ARTIFACT_DIR",
        cli_flag="--artifact-dir",
        cli_kwarg="artifact_dir",
        commands=frozenset({"run", "dispatch"}),
    ),
    FlagSpec(
        name="lazy_context",
        type="optional_bool",
        default=None,
        env_var="ABT_LAZY_CONTEXT",
        cli_flag="--lazy",
        cli_kwarg="lazy_context",
        commands=_COMPILE_COMMANDS,
    ),
    FlagSpec(
        name="live_compile",
        type="bool",
        default=False,
        env_var="ABT_LIVE_COMPILE",
        cli_flag="--live",
        cli_kwarg="live_compile",
        commands=_COMPILE_COMMANDS,
    ),
    FlagSpec(
        name="partial_parse",
        type="bool",
        default=True,
        env_var="ABT_PARTIAL_PARSE",
        cli_flag="--no-partial-parse",
        cli_kwarg="partial_parse",
        commands=_COMPILE_COMMANDS,
    ),
    FlagSpec(
        name="fail_fast",
        type="bool",
        default=False,
        cli_flag="--fail-fast",
        cli_kwarg="fail_fast",
        commands=frozenset({"test"}),
    ),
    FlagSpec(
        name="strict_tools",
        type="bool",
        default=False,
        commands=_COMPILE_COMMANDS,
        project_only=True,
    ),
    FlagSpec(
        name="sanitize_mcp_schemas",
        type="bool",
        default=True,
        commands=_COMPILE_COMMANDS,
        project_only=True,
    ),
    FlagSpec(
        name="offload_binary_content",
        type="bool",
        default=False,
        commands=_COMPILE_COMMANDS,
        project_only=True,
    ),
    FlagSpec(
        name="debug",
        type="bool",
        default=False,
        env_var="ABT_DEBUG",
        cli_flag="--debug",
        cli_kwarg="debug",
        commands=_DEBUG_COMMANDS,
    ),
)

_FLAG_BY_NAME = {spec.name: spec for spec in FLAG_REGISTRY}


def _normalize_optional_path(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def _coerce_flag_value(spec: FlagSpec, raw: Any) -> Any:
    if raw is None:
        return None
    if spec.type == "bool":
        return _coerce_yaml_bool(raw)
    if spec.type == "optional_bool":
        if isinstance(raw, bool):
            return raw
        return _coerce_yaml_bool(raw)
    if spec.type == "int":
        return int(raw)
    if spec.type == "float":
        return float(raw)
    if spec.type == "path":
        return _normalize_optional_path(str(raw))
    return str(raw).strip() if raw != "" else None


def _env_value_for_spec(spec: FlagSpec) -> Any:
    if spec.env_var is None:
        return None
    raw = os.environ.get(spec.env_var, "").strip()
    if not raw:
        return None
    if spec.type in ("bool", "optional_bool"):
        flag = env_flag_value(spec.env_var)
        if flag is not None:
            return flag
        return _coerce_yaml_bool(raw) if spec.type == "bool" else None
    if spec.type == "int":
        try:
            return int(raw)
        except ValueError:
            return None
    if spec.type == "float":
        try:
            return float(raw)
        except ValueError:
            return None
    return _normalize_optional_path(raw)


def _invert_partial_parse_cli(value: Any) -> Any:
    """``--no-partial-parse`` stores ``partial_parse=False`` in CLI map."""
    if value is True:
        return False
    return value


def _unknown_flags_message(raw_flags: Mapping[Any, Any]) -> str | None:
    unknown = sorted({str(k) for k in raw_flags} - _FLAG_BY_NAME.keys())
    valid = ", ".join(sorted(_FLAG_BY_NAME))
    lines: list[str] = []
    for key in unknown:
        close = difflib.get_close_matches(key, _FLAG_BY_NAME, n=1)
        advice = f"Did you mean '{close[0]}'?" if close else f"Valid flags: {valid}."
        lines.append(f"Ignoring unknown flag '{key}' under `flags:` in abt.yaml. {advice}")
    return " ".join(lines) or None


def unknown_project_flags_message(project_root: str | Path) -> str | None:
    """Human-readable note on ``abt.yaml`` ``flags:`` keys that are not in :data:`FLAG_REGISTRY`, else ``None``.

    Kept separate from :func:`read_project_flags` (called several times per invocation) so the CLI can show it once.
    """
    flags_raw = _load_abt_yaml(require_project_root(str(project_root))).get("flags")
    return _unknown_flags_message(flags_raw) if isinstance(flags_raw, dict) else None


def read_project_flags(project_root: str | Path) -> ProjectFlags:
    """Load ``flags:`` from ``abt.yaml``."""
    root = require_project_root(str(project_root))
    raw_abt = _load_abt_yaml(root)
    flags_raw = raw_abt.get("flags")
    raw_flags: dict[str, Any] = flags_raw if isinstance(flags_raw, dict) else {}

    merged: dict[str, Any] = {str(k): v for k, v in raw_flags.items() if v is not None}

    message = _unknown_flags_message(raw_flags)
    if message and (str(root), message) not in _unknown_flags_logged:
        _unknown_flags_logged.add((str(root), message))
        logger.warning(message)

    kwargs: dict[str, Any] = {}
    for spec in FLAG_REGISTRY:
        if spec.name in merged:
            kwargs[spec.name] = _coerce_flag_value(spec, merged[spec.name])
    return ProjectFlags(**kwargs)


def _resolve_one_flag(
    spec: FlagSpec,
    *,
    command: str,
    project: ProjectFlags,
    cli: Mapping[str, Any],
) -> tuple[str, Any]:
    if command not in spec.commands:
        return spec.name, spec.default

    value: Any = spec.default
    project_val = getattr(project, spec.name, None)
    if project_val is not None:
        value = project_val

    env_val = _env_value_for_spec(spec)
    if env_val is not None:
        if (spec.name == "stateless" and env_val is False) or (spec.name == "partial_parse" and env_val is False):
            value = False
        elif spec.name == "partial_parse" and env_val is True:
            value = True
        else:
            value = env_val

    cli_key = spec.cli_kwarg or spec.name
    if cli_key in cli:
        cli_val = cli[cli_key]
        if cli_val is not None:
            if spec.name == "partial_parse":
                value = _invert_partial_parse_cli(cli_val)
            else:
                value = cli_val

    if spec.type == "path":
        value = _normalize_optional_path(value) if value is not None else None
    return spec.name, value


def _validate_invocation_flags(flags: InvocationFlags) -> None:
    if flags.artifact_dir and not flags.stateless:
        raise AbtError("--artifact-dir requires --stateless.", code="E_CLI_USAGE")


def resolve_invocation_flags(
    *,
    project_root: str | Path,
    command: str,
    cli: Mapping[str, Any] | None = None,
) -> InvocationFlags:
    """Merge flags for one invocation. Precedence: CLI > env > yaml > defaults."""
    project = read_project_flags(project_root)
    cli_map = dict(cli or {})
    resolved: dict[str, Any] = {"command": command}

    lazy_cli: bool | None = None
    if "lazy" in cli_map:
        lazy_cli = cli_map.get("lazy")
    elif "lazy_context" in cli_map:
        lazy_cli = cli_map.get("lazy_context")
    elif "no_lazy" in cli_map and cli_map.get("no_lazy"):
        lazy_cli = False

    for spec in FLAG_REGISTRY:
        name, value = _resolve_one_flag(spec, command=command, project=project, cli=cli_map)
        if name == "lazy_context":
            if lazy_cli is not None:
                value = lazy_cli
            elif value is None:
                value = False
            resolved["lazy_context"] = bool(value)
            resolved["lazy_context_cli"] = lazy_cli
            continue
        resolved[name] = value

    if not resolved.get("stateless"):
        artifact_cli = cli_map.get("artifact_dir")
        artifact_env = _env_value_for_spec(_FLAG_BY_NAME["artifact_dir"])
        if not artifact_cli and not artifact_env:
            resolved["artifact_dir"] = None

    flags = InvocationFlags(**resolved)
    if command == "compile" and cli_map.get("artifact_dir"):
        raise AbtError(
            "--artifact-dir is only supported for 'run' and 'dispatch'.",
            code="E_CLI_USAGE",
        )
    _validate_invocation_flags(flags)
    return flags


def require_invocation_flags() -> InvocationFlags:
    flags = get_invocation_flags()
    if flags is None:
        msg = "Invocation flags are not active; call activate_invocation_flags() at command entry."
        raise RuntimeError(msg)
    return flags


@contextmanager
def invocation_flags_scope(
    *,
    project_root: str | Path,
    command: str,
    cli: Mapping[str, Any] | None = None,
) -> Iterator[InvocationFlags]:
    """Resolve and bind invocation flags for the current context."""
    flags = resolve_invocation_flags(project_root=project_root, command=command, cli=cli)
    token = activate_invocation_flags(flags)
    try:
        yield flags
    finally:
        reset_invocation_flags(token)


def registry_specs_for_command(command: str) -> tuple[FlagSpec, ...]:
    return tuple(spec for spec in FLAG_REGISTRY if command in spec.commands)


COMMANDS_WITH_FLAGS = frozenset({cmd for spec in FLAG_REGISTRY for cmd in spec.commands})


def cli_overrides_from_params(command: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """Map Click/runner kwargs to the CLI override dict for :func:`resolve_invocation_flags`."""
    cli: dict[str, Any] = {}
    p = dict(params)

    lazy = p.get("lazy")
    if lazy is True:
        cli["lazy"] = True
    elif lazy is False or p.get("no_lazy"):
        cli["lazy"] = False

    if p.get("no_partial_parse"):
        cli["partial_parse"] = True

    for spec in registry_specs_for_command(command):
        if spec.project_only or not spec.cli_kwarg:
            continue
        if spec.name in ("lazy_context", "partial_parse"):
            continue
        kw = spec.cli_kwarg
        if kw not in p:
            continue
        val = p[kw]
        if val is None:
            continue
        if spec.name in ("debug", "stateless", "live_compile"):
            # Toggle flags: explicit True or False from CLI
            cli[kw] = bool(val)
        elif spec.type == "bool":
            if val:
                cli[kw] = True
        elif spec.type == "path":
            normalized = _normalize_optional_path(str(val))
            if normalized is not None:
                cli[kw] = normalized
        else:
            cli[kw] = val

    return cli


def effective_lazy_context_for_bootstrap(cli_lazy: bool | None = None) -> bool | None:
    """Resolve ``lazy_context`` for bootstrap when the Click kwarg may be unset."""
    if cli_lazy is not None:
        return cli_lazy
    flags = get_invocation_flags()
    if flags is not None:
        if flags.lazy_context_cli is not None:
            return flags.lazy_context_cli
        return flags.lazy_context
    return None


def effective_no_partial_parse(cli_no_partial_parse: bool = False) -> bool:
    """True when the partial-parse cache must be skipped (CLI or flags)."""
    if cli_no_partial_parse:
        return True
    flags = get_invocation_flags()
    if flags is not None:
        return not flags.partial_parse
    return False


def effective_stateless(cli_stateless: bool = False, *, project_root: Path | str | None = None) -> bool:
    flags = get_invocation_flags()
    if flags is not None:
        return flags.stateless
    if cli_stateless:
        return True
    if project_root is not None:
        return resolve_invocation_flags(project_root=project_root, command="run", cli={}).stateless
    return False


def effective_fail_fast(cli_fail_fast: bool = False) -> bool:
    flags = get_invocation_flags()
    if flags is not None:
        return flags.fail_fast
    return cli_fail_fast


def effective_live_compile(cli_live: bool | None = None) -> bool:
    """True when compile should be live: start MCP servers and fail on failed fetches (CLI ``--live``/``--no-live`` wins).

    Off by default: no MCP server is started, a failed external-context or remote-skill fetch only warns, and
    ``test_suites`` stay out of manifest.json. ``--no-live`` overrides a project default
    (``flags.live_compile`` / env).
    """
    if cli_live is not None:
        return cli_live
    flags = get_invocation_flags()
    if flags is not None:
        return flags.live_compile
    return False


def effective_debug(
    cli_debug: bool | None = None,
    *,
    project_root: Path | str | None = None,
    command: str = "run",
    cli: Mapping[str, Any] | None = None,
) -> bool:
    """Whether CLI logging runs at DEBUG (CLI ``--debug`` / ``--no-debug`` wins)."""
    if cli_debug is not None:
        return cli_debug
    flags = get_invocation_flags()
    if flags is not None:
        return flags.debug
    if project_root is not None:
        return resolve_invocation_flags(project_root=project_root, command=command, cli=cli or {}).debug
    return False


def _runner_attrs_for_spec(spec: FlagSpec) -> tuple[str, ...]:
    if spec.name == "lazy_context":
        return ("lazy",)
    if spec.name == "partial_parse":
        return ("no_partial_parse",)
    kw = spec.cli_kwarg or spec.name
    return (kw,)


def cli_overrides_from_runner_opts(opts: Any) -> dict[str, Any]:
    """Build CLI override map from :class:`~abt.runner.cli_args.RunnerInvokeOptions`."""
    command = str(getattr(opts, "command", "run"))
    params: dict[str, Any] = {}
    for spec in registry_specs_for_command(command):
        if spec.project_only or not spec.cli_kwarg:
            continue
        for attr in _runner_attrs_for_spec(spec):
            if not hasattr(opts, attr):
                continue
            val = getattr(opts, attr)
            if spec.name in ("debug", "stateless", "live_compile"):
                if val is not None:
                    params[attr] = bool(val)
                break
            if val is None:
                break
            if spec.type == "bool" and not val:
                break
            params[attr] = val
            break
    cli = cli_overrides_from_params(command, params)
    # Forward explicit runner CLI args so :func:`resolve_invocation_flags` can reject
    # invalid command/flag combinations (e.g. ``--artifact-dir`` on ``compile``).
    artifact_dir = getattr(opts, "artifact_dir", None)
    if artifact_dir is not None and "artifact_dir" not in cli:
        cli["artifact_dir"] = artifact_dir
    return cli


def apply_invocation_flags_to_runner_opts(opts: Any, flags: InvocationFlags) -> None:
    """Copy resolved invocation flags onto runner opts (CLI/env/yaml merge)."""
    command = str(getattr(opts, "command", "run"))
    spec_names = {spec.name for spec in registry_specs_for_command(command)}

    if "stateless" in spec_names:
        opts.stateless = flags.stateless
    if "artifact_dir" in spec_names and command != "compile":
        opts.artifact_dir = flags.artifact_dir
    if "fail_fast" in spec_names and hasattr(opts, "fail_fast"):
        opts.fail_fast = flags.fail_fast
    if "lazy_context" in spec_names:
        if flags.lazy_context_cli is not None:
            opts.lazy = flags.lazy_context_cli
        elif flags.lazy_context:
            opts.lazy = True
    if "debug" in spec_names and hasattr(opts, "debug"):
        opts.debug = flags.debug


__all__ = [
    "COMMANDS_WITH_FLAGS",
    "FLAG_REGISTRY",
    "activate_invocation_flags",
    "apply_invocation_flags_to_runner_opts",
    "cli_overrides_from_params",
    "cli_overrides_from_runner_opts",
    "effective_debug",
    "effective_fail_fast",
    "effective_lazy_context",
    "effective_lazy_context_for_bootstrap",
    "effective_live_compile",
    "effective_no_partial_parse",
    "effective_stateless",
    "get_invocation_flags",
    "invocation_flags_scope",
    "partial_parse_cache_enabled",
    "read_project_flags",
    "registry_specs_for_command",
    "require_invocation_flags",
    "reset_invocation_flags",
    "resolve_invocation_flags",
    "unknown_project_flags_message",
]
