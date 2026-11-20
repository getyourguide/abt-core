"""External-approval plugin registry — entry-point discovery + @external_approval_for decorator.

Registration fails fast (loud TypeError) if:
- class doesn't subclass BaseExternalApproval
- any @final method was overridden
- ConfigSchema / OptionsSchema aren't BaseModel subclasses
- ConfigSchema has obvious secret-named fields (*_token/*_key/*_secret/password)
  that aren't declared as ``SecretStr``
"""

from __future__ import annotations

import re
import types
import typing
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Union

from pydantic import BaseModel, SecretStr

from abt.contracts.registry import DuplicateProviderError, PluginRegistry

if TYPE_CHECKING:
    from abt.infra.approvals.external_approval import BaseExternalApproval

_ENTRY_POINT_GROUP = "abt.external_approvals"
_APPROVAL_ATTR = "__abt_external_approval_type__"
_SECRET_FIELD_PATTERN = re.compile(r"(_token|_key|_secret|password)$", re.IGNORECASE)
_FINAL_METHODS = ("request_prompt", "preflight", "poll", "mark_resolved", "_authorize")


def _unwrap_annotation_to_core_type(annotation: typing.Any) -> typing.Any:
    """Return the "core" type from a pydantic field annotation.

    Handles (in order):

    - ``Annotated[X, ...]`` → ``X``
    - ``Optional[X]`` / ``Union[X, None]`` / ``X | None`` (PEP-604) → ``X``

    Uses :func:`typing.get_origin` / :func:`typing.get_args` so both
    ``typing.Union[X, None]`` (which exposes ``__origin__``) and
    ``X | None`` (``types.UnionType``, which does *not* expose ``__origin__``)
    are handled uniformly.
    """
    # Unwrap Annotated[X, metadata, ...] → X
    origin = typing.get_origin(annotation)
    if origin is Annotated:
        annotation = typing.get_args(annotation)[0]
        origin = typing.get_origin(annotation)

    # Unwrap Optional[X] / X | None. typing.get_origin normalises to:
    #   typing.Union[X, None]  → typing.Union
    #   X | None (PEP-604)     → types.UnionType
    if origin is Union or origin is types.UnionType:
        non_none_args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(non_none_args) == 1:
            return non_none_args[0]
        # Multi-type union (e.g. ``SecretStr | str | None``) — return as-is so
        # the caller raises; mixing SecretStr with plaintext defeats the SecretStr guard.
        return annotation

    return annotation


# ------------------------------------------------------------------
# Validation helpers (must be defined before _APPROVALS_REGISTRY below,
# which references _validate_adapter as a constructor argument at import time)
# ------------------------------------------------------------------


def _validate_adapter(cls: type, type_name: str) -> None:
    from abt.infra.approvals.external_approval import BaseExternalApproval

    if not (isinstance(cls, type) and issubclass(cls, BaseExternalApproval)):
        raise TypeError(
            f"{cls!r} must subclass BaseExternalApproval "
            f"(add `class {getattr(cls, '__name__', '?')}(BaseExternalApproval): ...`)"
        )

    # @final methods must not be overridden
    for method_name in _FINAL_METHODS:
        if getattr(cls, method_name) is not getattr(BaseExternalApproval, method_name):
            raise TypeError(
                f"{cls.__name__}.{method_name} is @final and cannot be overridden. "
                f"Override post / fetch_decision / update_resolved / resolve_groups instead."
            )

    # ConfigSchema / OptionsSchema must be BaseModel subclasses
    for schema_attr in ("ConfigSchema", "OptionsSchema"):
        schema_cls = getattr(cls, schema_attr, None)
        if schema_cls is None or not (isinstance(schema_cls, type) and issubclass(schema_cls, BaseModel)):
            raise TypeError(f"{cls.__name__}.{schema_attr} must be a pydantic.BaseModel subclass")

    # Abstract methods must all be implemented
    for abstract_name in ("post", "fetch_decision", "update_resolved"):
        method = getattr(cls, abstract_name, None)
        if method is not None and getattr(method, "__isabstractmethod__", False):
            raise TypeError(f"{cls.__name__}.{abstract_name} is abstract; implement it before registering.")

    # nudge toward SecretStr on obvious credential fields.
    # Accept any of: ``SecretStr``, ``SecretStr | None``, ``Optional[SecretStr]``,
    # ``Annotated[SecretStr, ...]`` (and combinations thereof).
    config_schema: type[BaseModel] = cls.ConfigSchema
    for field_name, field_info in config_schema.model_fields.items():
        if not _SECRET_FIELD_PATTERN.search(field_name):
            continue
        inner = _unwrap_annotation_to_core_type(field_info.annotation)
        if inner is not SecretStr:
            raise TypeError(
                f"{cls.__name__}.ConfigSchema.{field_name} looks like a credential field "
                f"(matches *_token/*_key/*_secret/password) but is not declared as "
                f"pydantic.SecretStr. Declare it as SecretStr so secrets are never "
                f"persisted to disk."
            )


def _is_approval_like(obj: object) -> bool:
    from abt.infra.approvals.external_approval import BaseExternalApproval

    return isinstance(obj, type) and issubclass(obj, BaseExternalApproval)


def _raise_duplicate(name: str, existing: type, new: type) -> None:
    raise DuplicateProviderError(name, [repr(existing), repr(new)])


_APPROVALS_REGISTRY = PluginRegistry[type["BaseExternalApproval"]](
    entry_point_group=_ENTRY_POINT_GROUP,
    attr_mark=_APPROVAL_ATTR,
    module_prefix="_abt_approval",
    module_kind="approval provider",
    entrypoint_accept=_is_approval_like,
    project_accept=lambda attr, _typ: _is_approval_like(attr),
    load_builtins=lambda: {},
    validate=_validate_adapter,
    on_duplicate=_raise_duplicate,
)


def external_approval_for(type_name: str):
    """Class decorator that marks an adapter for discovery under *type_name*.

    Usage::

        @external_approval_for("pagerduty")
        class PagerDutyExternalApproval(BaseExternalApproval):
            ...
    """

    def _decorator(cls: type) -> type:
        setattr(cls, _APPROVAL_ATTR, str(type_name).strip())
        return cls

    return _decorator


def require_external_approval(type_name: str, *, providers_dir: Path | None = None) -> type[BaseExternalApproval]:
    """Resolve the ``BaseExternalApproval`` subclass registered under *type_name*."""
    cls = _APPROVALS_REGISTRY.resolve(type_name, providers_dir=providers_dir)
    if cls is None:
        known = ", ".join(sorted(_APPROVALS_REGISTRY.all_names(providers_dir=providers_dir))) or "(none)"
        raise KeyError(
            f"No external-approval adapter registered for type={type_name!r}. "
            f"Known types: {known}. "
            f"Install a package that registers 'abt.external_approvals' entry points, "
            f"or use @external_approval_for({type_name!r}) in your providers/ directory."
        )
    return cls


__all__ = [
    "DuplicateProviderError",
    "external_approval_for",
    "require_external_approval",
]
