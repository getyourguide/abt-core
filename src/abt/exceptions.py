"""Typed exceptions for abt-core (user-facing and internal).

Library and CLI callers can catch :class:`AbtError` (or subclasses) instead of
matching message strings. Optional ``code`` values are stable for docs and CI.

Stable error codes (prefix ``E_``):

=================================== ===========================================================
Code                                Meaning
=================================== ===========================================================
``E_NO_PROFILE``                    No active profile; ``activate_project`` was not called.
``E_NO_PROJECT_CONFIG``             No active project config.
``E_UNKNOWN_AGENT``                 Agent name not found in the loaded registry.
``E_AGENT_NOT_COMPILED``            Agent is present in the manifest but its prompts were never
                                    rendered (the manifest came from a selective ``-s`` compile).
``E_LOOM_AGENT_NOT_COMPILED``       A loom upstream agent has no usable prompt (published with
                                    ``strip_prompts: true``); import it with ``mode: remote``.
``E_REGISTRY_NOT_INITIALIZED``      ``reload_registry_from_manifest`` was not called first.
``E_MANIFEST_MISSING``              ``--manifest`` path does not exist.
``E_CLI_USAGE``                     Invalid combination of CLI flags.
``E_HANDLER_FAILED``                An ``on_success``/``on_failure`` handler raised an exception.
``E_HANDLER_UNKNOWN``               A frontmatter or config reference names a handler class that is
                                    not in the registry.
``E_HANDLER_DUPLICATE``             Two handler modules under ``paths.handlers`` declare the same class
                                    name.
``E_HANDLER_INVALID``               A frontmatter ``on_success`` / ``on_failure`` entry is
                                    structurally malformed (not a string or single-key map).
``E_HANDLER_INVALID_KWARG``         A handler use-site passes a kwarg that is not accepted by the
                                    class' ``__init__`` signature.
``E_HANDLER_MISSING_KWARG``         A handler use-site omits a required ``__init__`` parameter.
``E_HANDLER_IMPORT_FAILED``         A module under ``paths.handlers`` raised during import.
``E_ACTIVATION_ACCESS_DENIED``      A ``subagents:`` edge targets a ``private`` agent in a
                                    different ``group`` (dbt-style group-scoped access).
``E_UNKNOWN_WORKFLOW``              Workflow name not found in the loaded manifest.
``E_WORKFLOW_HANDLER_FAILED``       Workflow lifecycle handler dispatch raised (lenient policy).
``E_PUBLISH_NO_CONFIG``             No ``publish:`` section in ``abt.yaml`` and no ``--local``.
``E_PUBLISH_NO_PUBLIC_AGENTS``      Manifest has no ``access: public`` agents to publish.
``E_PUBLISH_UPLOAD_FAILED``         Upload to a configured target failed.
``E_PUBLISH_INVALID_TARGET``        Unknown publish target type.
``E_PUBLISH_COMPILE_NEEDED``        Auto-compile failed to produce a manifest.
``E_PROFILES_DIR_MISSING``          ``--profiles-dir`` was given but holds no ``profiles.yaml``.
``E_INVALID_PROFILES_YAML``         ``profiles.yaml`` is not valid YAML (message names file, line, column).
``E_APPROVAL_STORE_UNSUPPORTED``    A custom approval store lacks ``record_decision``, which ``abt approvals
                                    resume`` needs.
``E_APPROVAL_STORE_ACCESS_DENIED``  The DynamoDB approval store lacks ``dynamodb:Scan`` on the ``GSI1`` index
                                    ARN, which ``abt approvals list`` needs.
``E_PROFILE_ENV_MALFORMED``         ``ABT_TARGET__<target>__*`` env var name doesn't match a
                                    known scalar field or CREDENTIALS/ENV/MODEL_KWARGS/PROVIDERS
                                    section.
``E_ENV_VAR_MISSING``               ``{{ env_var('NAME') }}`` and ``NAME`` is unset with no
                                    default given (profiles.yaml, MCP source JSON, or any other
                                    config resolved via ``abt.secrets.deep_resolve``).
``E_ENV_VAR_TEMPLATE``              ``{{ ... }}`` is not valid ``env_var(...)`` syntax, or ``env_var()`` is
                                    used in an agent, ``prompts/*.md`` or ``context/*.md`` body.
``E_RECURSION_LIMIT_TOO_LOW``        ``recursion_limit`` can't fit ``model_call_limit.max_model_calls``
                                    round-trips through the agent's own middleware-node stack.
``E_UNKNOWN_RESOURCE_REF``          An agent's ``sources:``/``exposures:``/``retrievers:``/
                                    ``transformers:`` names no discovered resource of that kind.
``E_TRIGGER_REF_MISSING``           A workflow's ``trigger:`` names no ``triggers/*.yaml`` file.
``E_EVENT_SCOPE``                   ``{{ event.* }}`` used outside a trigger binding's ``vars:``
                                    (legal there only).
``E_DISPATCH_REQUEST_INVALID``      A queue-decoded ``DispatchRequest`` is missing/has an empty
                                    ``selector`` — rejected loudly rather than silently mis-dispatched.
=================================== ===========================================================
"""

from __future__ import annotations

# Published site, not a repo path: a pip install ships no docs/ directory, so hints and help text link here.
DOCS_BASE_URL = "https://getyourguide.github.io/abt-core/"

__all__ = [
    "DOCS_BASE_URL",
    "AbtError",
    "BudgetConfigError",
    "CompilationError",
    "DuplicateToolNameError",
    "EnvVarResolutionError",
    "InternalError",
    "ManifestError",
    "ProfileError",
    "ProjectConfigError",
    "RecursionLimitConfigError",
    "RuntimeExecutionError",
    "TimeoutConfigError",
    "raise_boundary_error",
]


class AbtError(Exception):
    """Base for user-facing abt errors."""

    def __init__(
        self,
        msg: str,
        *,
        code: str | None = None,
        hint: str | None = None,
        exit_code: int = 2,
    ) -> None:
        super().__init__(msg)
        self.message = msg
        self.code = code
        self.hint = hint
        #: Process exit code when the CLI handles this error (default 2 = usage/config).
        self.exit_code = exit_code

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


class ProjectConfigError(AbtError):
    """Invalid or inconsistent project configuration (``abt.yaml``, paths, etc.)."""


class ProfileError(AbtError):
    """Invalid ``profiles.yaml`` or profile resolution."""


class EnvVarResolutionError(AbtError):
    """``{{ env_var(...) }}`` resolution failure (missing var, no default; or malformed syntax).

    Raised from :mod:`abt.secrets` — shared by every config resolved through
    ``deep_resolve`` (profiles.yaml, MCP source JSON, approvals resource config). Distinct
    from ``abt.context.namespace.EnvVarError``, which is the compile-time Jinja ``env_var()``
    callable used in prompt templating — different base class, different resolution timing.
    """


class ManifestError(AbtError):
    """Invalid agent manifest, frontmatter, or graph (compile-time)."""


class CompilationError(AbtError):
    """Compile workflow failure (after manifest parse, during graph build)."""


class TimeoutConfigError(CompilationError):
    """Invalid graceful/hard timeout relationship between parent and subagent."""


class BudgetConfigError(CompilationError):
    """Invalid max_model_calls / max_total_tokens relationship between parent and subagent."""


class RecursionLimitConfigError(CompilationError):
    """``recursion_limit`` too low to reach ``model_call_limit.max_model_calls`` model round-trips.

    Every ``before_model``/``after_model`` middleware hook compiles to its own LangGraph
    node, so ``recursion_limit`` is consumed faster than raw model-call count.
    """


class DuplicateToolNameError(CompilationError):
    """Two or more tools bound to the same agent share one bare tool name.

    Independent MCP servers are free to name their tools however they like —
    but binding two same-named tools to one agent is ambiguous for both the
    LLM (which one does a given tool_call resolve to?) and any middleware
    that matches by bare name (e.g. ``collapse``).
    """


class RuntimeExecutionError(AbtError):
    """Agent run / orchestration failure."""


class InternalError(AbtError):
    """Unexpected internal state; likely a bug."""


def raise_boundary_error(
    exc: BaseException,
    *,
    default_code: str = "E_RUNTIME",
    hint: str | None = None,
    exit_code: int = 1,
) -> AbtError:
    """Normalize boundary exceptions to typed :class:`AbtError` for CLI/SDK callers."""
    if isinstance(exc, AbtError):
        return exc
    from abt.checkpoint.thread_id import CheckpointConfigError

    if isinstance(exc, CheckpointConfigError):
        return RuntimeExecutionError(
            str(exc),
            code=getattr(exc, "code", None) or "E_CHECKPOINT_CONFIG",
            hint=hint,
            exit_code=exit_code,
        )
    if isinstance(exc, ValueError):
        return RuntimeExecutionError(str(exc), code=default_code, hint=hint, exit_code=exit_code)
    if isinstance(exc, (FileNotFoundError, RuntimeError)):
        return RuntimeExecutionError(str(exc), code=default_code, hint=hint, exit_code=exit_code)
    return InternalError(str(exc), code="E_INTERNAL", hint=hint, exit_code=exit_code)
