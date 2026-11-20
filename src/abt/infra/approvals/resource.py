"""Approval resource resolution choke point.

``resolve_approval_resource(workflow_approvals, project_approvals)`` is the
ONLY place that turns the YAML config into a
:class:`ResolvedApprovalResource` ready for use by the gate.

Precedence: workflow ``approvals.use`` > project ``approvals.default`` > on_unresolved.
Both ``ConfigSchema`` and ``OptionsSchema`` are validated against the adapter
at this point (compile-time equivalent; also enforced at run time).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel

from abt.infra.approvals.models import AuthorizedApprovers, EmptyConfig, EmptyOptions
from abt.log import get_logger

log = get_logger(__name__)


class ResolvedApprovalResource(BaseModel):
    """Fully resolved approval resource ready for gate creation."""

    model_config = {"frozen": True, "arbitrary_types_allowed": True}

    name: str
    type: str
    adapter_cls: Any  # type[BaseExternalApproval] — Any to avoid heavy import
    config: BaseModel
    options: BaseModel
    allowed_approvers: AuthorizedApprovers


def _coerce_id_list(raw: Any, *, field: str, context: str) -> list[str]:
    """Validate *raw* as a list of identifier strings.

    Refuses scalars on purpose: a YAML typo like ``users: U_ALICE`` (missing
    the leading ``-``) would silently become ``["U", "_", "A", ...]`` because
    ``list("U_ALICE")`` is a list of characters and pydantic happily accepts
    it as a ``list[str]``.  An ACL with mangled ids fails closed at runtime, but the operator never sees
    *why*, so the bad shape is rejected at config-load time instead.
    """
    if raw is None:
        return []
    if isinstance(raw, str | bytes) or not isinstance(raw, list | tuple):
        hint = ""
        if isinstance(raw, str):
            hint = f" Did you forget the YAML list dash? Use:\n  {field}:\n    - {raw}"
        raise ValueError(
            f"approvals {context}.{field} must be a list of strings, got {type(raw).__name__} ({raw!r}).{hint}"
        )
    out: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"approvals {context}.{field}[{i}] must be a non-empty string, got {type(item).__name__} ({item!r})"
            )
        out.append(item)
    return out


def _build_authorized_approvers(raw: dict | None, *, context: str = "allowed_approvers") -> AuthorizedApprovers:
    if raw is None:
        return AuthorizedApprovers()
    if not isinstance(raw, dict):
        raise ValueError(
            f"approvals {context} must be a mapping with 'users' and/or 'groups' keys, got {type(raw).__name__}"
        )
    return AuthorizedApprovers(
        users=_coerce_id_list(raw.get("users"), field="users", context=context),
        groups=_coerce_id_list(raw.get("groups"), field="groups", context=context),
    )


#: Accepted values for ``approvals.on_unresolved`` (authoritative; keep in
#: sync with ``docs/build/approvals.md`` + ``docs/reference/workflow-schema.md``):
#:
#: * ``raise``   — no resolvable resource ⇒ raise ``ValueError`` (fail loud).
#: * ``warn``    — no resolvable resource ⇒ log a warning and return the
#:                 sentinel; ``confirmation_required`` tools fall back to
#:                 their ``on_missing_gate`` policy.
#: * ``disable`` — same as ``warn`` but silent: operator has explicitly
#:                 opted out of external approvals for this project.
_ON_UNRESOLVED_CHOICES = frozenset({"raise", "warn", "disable"})


def resolve_approval_resource(
    *,
    workflow_approvals: dict[str, Any] | None,
    project_approvals: dict[str, Any] | None,
    providers_dir: Path | None = None,
) -> ResolvedApprovalResource:
    """Resolve the approval resource for this workflow run.

    *workflow_approvals* is the raw ``approvals:`` block from the workflow YAML.
    *project_approvals* is the raw ``approvals:`` section from ``abt.yaml``.
    *providers_dir* is the project's ``providers/`` directory, if the caller has
    one — lets a project override or add an external-approval adapter locally
    without publishing a package (same precedence as every other extension point).

    Raises:
        ValueError: if no resource can be resolved and ``on_unresolved='raise'``.
        ValueError: if ``approvals.on_unresolved`` is not one of the
            documented choices (``raise`` / ``warn`` / ``disable``).
        KeyError: if the resolved adapter type is not registered.
    """
    from abt.infra.approvals.registry import require_external_approval

    wf_approvals = workflow_approvals or {}
    proj_approvals = project_approvals or {}

    # Shape validation: YAML is forgiving (a list where a dict was expected
    # becomes a Python list), so without these isinstance checks a malformed
    # ``approvals.resources`` or wrong-typed ``default``/``on_unresolved``
    # would surface later as an opaque ``AttributeError`` on ``.get(...)``.
    # Fail fast with a message that points at the offending key instead.
    resources_raw: Any = proj_approvals.get("resources")
    if resources_raw is not None and not isinstance(resources_raw, dict):
        raise ValueError(
            "abt.yaml 'approvals.resources' must be a mapping of "
            f"<name>: <resource-def>, got {type(resources_raw).__name__} "
            f"({resources_raw!r})."
        )
    resources: dict[str, Any] = resources_raw or {}

    default_raw: Any = proj_approvals.get("default")
    if default_raw is not None and not isinstance(default_raw, str):
        raise ValueError(
            "abt.yaml 'approvals.default' must be a string (resource name), "
            f"got {type(default_raw).__name__} ({default_raw!r})."
        )
    default_resource_name: str | None = default_raw or None

    on_unresolved_raw: Any = proj_approvals.get("on_unresolved", "raise")
    if not isinstance(on_unresolved_raw, str):
        raise ValueError(
            "abt.yaml 'approvals.on_unresolved' must be one of "
            f"{sorted(_ON_UNRESOLVED_CHOICES)} (string), got "
            f"{type(on_unresolved_raw).__name__} ({on_unresolved_raw!r})."
        )
    if on_unresolved_raw not in _ON_UNRESOLVED_CHOICES:
        raise ValueError(
            f"abt.yaml 'approvals.on_unresolved' must be one of "
            f"{sorted(_ON_UNRESOLVED_CHOICES)}, got {on_unresolved_raw!r}."
        )
    on_unresolved: str = on_unresolved_raw

    # --- resolve resource name ---
    resource_name: str | None = wf_approvals.get("use") or default_resource_name

    if not resource_name:
        if on_unresolved == "raise":
            raise ValueError(
                "No approval resource resolved for this workflow. "
                "Set 'approvals.use' in the workflow YAML or 'approvals.default' "
                "in abt.yaml."
            )
        # ``warn`` = audible fallback; ``disable`` = silent opt-out the
        # operator explicitly asked for. Both return the sentinel so the
        # caller can fall back to the tool's ``on_missing_gate``.
        if on_unresolved == "warn":
            log.warning(
                "No approval resource resolved (on_unresolved=%r); "
                "confirmation_required tools will use on_missing_gate fallback.",
                on_unresolved,
            )
        # Return a sentinel that disables external approvals
        return ResolvedApprovalResource(
            name="",
            type="",
            adapter_cls=None,
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed_approvers=AuthorizedApprovers(),
        )

    # --- look up resource definition ---
    resource_def_raw: Any = resources.get(resource_name)
    if resource_def_raw is None:
        known = ", ".join(sorted(resources)) if resources else "(none)"
        raise ValueError(
            f"Approval resource {resource_name!r} referenced but not defined in "
            f"abt.yaml under 'approvals.resources'. Known resources: {known}"
        )
    # A mis-typed resource (e.g. ``slack_oncall: "C0MOCK00003"`` or a YAML list)
    # would otherwise crash later as an opaque ``AttributeError`` on
    # ``.get("type")``. Fail at the boundary with an actionable message.
    if not isinstance(resource_def_raw, dict):
        raise ValueError(
            f"abt.yaml 'approvals.resources.{resource_name}' must be a mapping "
            f"with 'type'/'config'/'allowed_approvers' keys, got "
            f"{type(resource_def_raw).__name__} ({resource_def_raw!r}). "
            "Did you forget the nested keys?"
        )
    resource_def: dict[str, Any] = resource_def_raw

    resource_type: str = resource_def.get("type") or ""
    if not resource_type:
        raise ValueError(f"Approval resource {resource_name!r} is missing required 'type' field.")

    # --- look up adapter ---
    adapter_cls = require_external_approval(resource_type, providers_dir=providers_dir)

    # --- validate config (expand env_var(...) calls + optional profile credentials) ---
    from abt.secrets import deep_resolve

    raw_config_raw: Any = resource_def.get("config")
    if raw_config_raw is not None and not isinstance(raw_config_raw, dict):
        raise ValueError(
            f"abt.yaml 'approvals.resources.{resource_name}.config' must be a "
            f"mapping, got {type(raw_config_raw).__name__} ({raw_config_raw!r})."
        )
    raw_config: dict = deep_resolve(raw_config_raw or {})

    # If the resource declares ``credentials: <namespace>``, merge the profile
    # credentials dict into config (same pattern as exposures/sources).
    credentials_raw: Any = resource_def.get("credentials")
    if credentials_raw is not None and not isinstance(credentials_raw, str):
        raise ValueError(
            f"abt.yaml 'approvals.resources.{resource_name}.credentials' must "
            f"be a string (profile credentials namespace), got "
            f"{type(credentials_raw).__name__} ({credentials_raw!r})."
        )
    credentials_ns: str = (credentials_raw or "").strip()
    if credentials_ns:
        try:
            from abt.profiles._context import get_profile

            profile_creds = get_profile().get_credentials(credentials_ns)
            # Profile creds take lower precedence than explicit config keys.
            merged = {**profile_creds, **raw_config}
            raw_config = merged
        except Exception as exc:
            log.warning(
                "Approval resource %r: failed to load credentials namespace %r from profile: %s",
                resource_name,
                credentials_ns,
                exc,
            )
    try:
        config_obj: BaseModel = adapter_cls.ConfigSchema.model_validate(raw_config)
    except Exception as exc:
        raise ValueError(
            f"Approval resource {resource_name!r} config is invalid for adapter {resource_type!r}: {exc}"
        ) from exc

    # --- validate options (workflow-level overrides) ---
    raw_options: dict = wf_approvals.get("options") or {}
    try:
        options_obj: BaseModel = adapter_cls.OptionsSchema.model_validate(raw_options)
    except Exception as exc:
        raise ValueError(f"Workflow approvals.options invalid for adapter {resource_type!r}: {exc}") from exc

    # --- resolve allowed approvers ---
    resource_approvers = _build_authorized_approvers(
        resource_def.get("allowed_approvers"),
        context=f"resources.{resource_name}.allowed_approvers",
    )
    workflow_approvers_raw = wf_approvals.get("allowed_approvers")
    workflow_approvers = (
        _build_authorized_approvers(
            workflow_approvers_raw,
            context="workflow.approvals.allowed_approvers",
        )
        if workflow_approvers_raw is not None
        else None
    )
    from abt.infra.approvals.authorization import resolve_allowed_approvers

    effective_approvers = resolve_allowed_approvers(workflow_approvers, resource_approvers)

    if not effective_approvers.users and not effective_approvers.groups:
        log.warning(
            "Approval resource %r has empty allowed_approvers; runtime will reject every decision (fail-closed).",
            resource_name,
        )

    return ResolvedApprovalResource(
        name=resource_name,
        type=resource_type,
        adapter_cls=adapter_cls,
        config=config_obj,
        options=options_obj,
        allowed_approvers=effective_approvers,
    )


def resolve_approval_resource_by_name(
    resource_name: str,
    *,
    project_approvals: dict[str, Any] | None,
    workflow_approvals: dict[str, Any] | None = None,
    providers_dir: Path | None = None,
) -> ResolvedApprovalResource:
    """Resolve a specific named resource from the project.

    Used when an :class:`~abt.infra.approvals.models.Approval` row carries a
    ``resource_name`` that must be looked up directly (resume phase; manual
    ``abt approvals poll``) rather than going through the workflow-vs-default
    precedence dance in :func:`resolve_approval_resource`.

    *workflow_approvals* may still be provided for per-workflow ``options`` or
    ``allowed_approvers`` overrides; if omitted, only resource defaults apply.
    """
    if not resource_name:
        raise ValueError("resource_name must be a non-empty string")
    # Delegate to the primary resolver by synthesising a workflow-use block so
    # the single code path handles validation, credentials merge, and ACLs.
    synthetic_wf = dict(workflow_approvals or {})
    synthetic_wf["use"] = resource_name
    return resolve_approval_resource(
        workflow_approvals=synthetic_wf,
        project_approvals=project_approvals,
        providers_dir=providers_dir,
    )


__all__ = [
    "ResolvedApprovalResource",
    "resolve_approval_resource",
    "resolve_approval_resource_by_name",
]
