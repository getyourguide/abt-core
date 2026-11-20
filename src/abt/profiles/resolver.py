"""Resolve ``{{ env_var(...) }}`` calls into :class:`ProfileTarget` (see :mod:`abt.secrets`)."""

from __future__ import annotations

import os
from typing import Any

from abt.exceptions import EnvVarResolutionError
from abt.log import get_logger
from abt.profiles.loader import RawProfileTarget
from abt.profiles.models import ProfileTarget
from abt.secrets import deep_resolve, resolve_value

logger = get_logger(__name__)


def _coerce_credentials(
    data: dict[str, Any],
    *,
    required_namespaces: frozenset[str] | None,
) -> dict[str, dict[str, str]]:
    """Resolve every ``credentials.<namespace>`` that's actually present, best-effort.

    A namespace in *required_namespaces* must resolve cleanly (a resolution failure
    raises, and an entirely absent required namespace raises too) — the current
    selection genuinely needs it. Every *other* namespace is still attempted (so a
    perfectly fine namespace nothing declared as "required" — e.g. a workflow source
    a selected agent doesn't own but might still legitimately read via
    ``get_credentials`` at dispatch time — stays available); a namespace that fails
    to resolve and isn't required is silently dropped rather than blocking the whole
    profile. *required_namespaces* ``None`` means no scope was computed — resolve
    everything eagerly, raising on the first failure. A whole-project compile passes an
    empty set instead, so an unused namespace with an unset variable does not fail it.
    """
    cred = data.get("credentials")
    if not isinstance(cred, dict):
        cred = {}

    out: dict[str, dict[str, str]] = {}
    for ns, inner in cred.items():
        if not isinstance(inner, dict):
            continue
        ns_key = str(ns)
        if required_namespaces is None or ns_key in required_namespaces:
            out[ns_key] = {str(k): resolve_value(str(v)) for k, v in inner.items()}
            continue
        try:
            out[ns_key] = {str(k): resolve_value(str(v)) for k, v in inner.items()}
        except EnvVarResolutionError as exc:
            logger.debug(
                "credentials.%s not required by the current selection and failed to resolve "
                "(dropped, not treated as fatal): %s",
                ns_key,
                exc,
            )
            continue

    if required_namespaces is not None:
        missing = sorted(ns for ns in required_namespaces if not isinstance(cred.get(ns), dict))
        if missing:
            raise EnvVarResolutionError(
                f"Required credentials namespace(s) {missing!r} missing from profiles.yaml "
                "(referenced by a selected agent's tools).",
                code="E_PROFILE_MISSING_NAMESPACE",
            )
    return out


def _coerce_env(data: dict[str, Any], *, required_env_vars: frozenset[str] | None) -> dict[str, str]:
    """Resolve every ``env:`` key that's present, best-effort — every key when
    *required_env_vars* is ``None`` (no selector, unchanged behavior). Otherwise a
    key in *required_env_vars* must resolve (raises on failure); any other key is
    still attempted so legitimately-working, unrelated env vars stay published —
    only a key that both fails *and* isn't required is silently dropped."""
    env = data.get("env")
    if not isinstance(env, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in env.items():
        key = str(k)
        try:
            out[key] = resolve_value(str(v))
        except EnvVarResolutionError as exc:
            if required_env_vars is None or key in required_env_vars:
                raise
            logger.debug(
                "env.%s not required by the current selection and failed to resolve "
                "(dropped, not treated as fatal): %s",
                key,
                exc,
            )
            continue
    return out


def _apply_model_env_fallbacks(data: dict[str, Any]) -> None:
    mid = (data.get("model_id") or "").strip()
    if not mid:
        env_model = os.environ.get("BEDROCK_MODEL_ID", "").strip()
        if env_model:
            # ``BEDROCK_MODEL_ID`` is by definition a Bedrock id; provider selection now
            # lives in the model_id prefix, so qualify it unless already prefixed
            # (case-insensitive, to avoid double-prefixing ``Bedrock_Converse:…``).
            if not env_model.lower().startswith("bedrock_converse:"):
                env_model = f"bedrock_converse:{env_model}"
            data["model_id"] = env_model


class CredentialResolver:
    """Build a validated :class:`ProfileTarget` from a raw profile target block.

    Model config (``model_id``/``region``/etc) is always resolved eagerly — every
    run needs it. ``credentials``/``env`` are resolved eagerly for every entry when
    *required_namespaces*/*required_env_vars* are ``None`` (no compile selector —
    whole-project compile, unchanged behavior). Otherwise every namespace/var is
    still attempted best-effort — so a namespace/var nothing declared "required"
    stays available if it happens to work — but only entries in
    *required_namespaces*/*required_env_vars* must succeed: a required entry that
    fails to resolve, or a required namespace missing entirely, raises
    :class:`~abt.exceptions.EnvVarResolutionError`; a non-required entry that fails
    is silently dropped instead. ``providers:`` is always resolved eagerly
    regardless (out of scope for selector-scoping).
    """

    def resolve(
        self,
        raw: RawProfileTarget,
        *,
        required_namespaces: frozenset[str] | None = None,
        required_env_vars: frozenset[str] | None = None,
    ) -> ProfileTarget:
        block = dict(raw.output_block)
        scalar_block = {k: v for k, v in block.items() if k not in ("credentials", "env", "_providers_raw")}
        resolved = deep_resolve(scalar_block)
        _apply_model_env_fallbacks(resolved)

        env_map = _coerce_env(block, required_env_vars=required_env_vars)
        cred = _coerce_credentials(block, required_namespaces=required_namespaces)

        model_kwargs = resolved.get("model_kwargs")
        payload: dict[str, Any] = {
            "target_name": str(raw.target_name or ""),
            "model_id": str(resolved.get("model_id") or "").strip(),
            "region": str(resolved.get("region") or ""),
            "max_tokens": int(resolved.get("max_tokens", 10_000)),
            "credentials": cred,
            "env": env_map,
            "model_kwargs": model_kwargs if isinstance(model_kwargs, dict) else {},
        }
        # Defer numeric coercion to pydantic so that bad inputs surface as a
        # structured ``ValidationError`` (with field path and constraint) rather
        # than a raw ``ValueError`` from ``float()`` / ``int()``.  Pydantic also
        # natively coerces "" / whitespace strings — we just normalise strings so
        # that an env-substituted "  " is treated the same as "unset".
        for key in ("temperature", "timeout", "max_retries"):
            value = resolved.get(key)
            if isinstance(value, str):
                value = value.strip()
            if value not in (None, ""):
                payload[key] = value

        providers_raw = block.get("_providers_raw")
        if isinstance(providers_raw, dict):
            providers = {}
            for name, cfg in providers_raw.items():
                if isinstance(cfg, dict):
                    resolved_cfg = deep_resolve(dict(cfg))
                    providers[str(name)] = {
                        "type": str(resolved_cfg.get("type", name)),
                        "model_id": resolved_cfg.get("model_id"),
                        "region": str(resolved_cfg.get("region", "")),
                        "credentials": _coerce_credentials(resolved_cfg, required_namespaces=None),
                    }
            payload["providers"] = providers

        return ProfileTarget.model_validate(payload)
