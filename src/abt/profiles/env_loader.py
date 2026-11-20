"""Build a ``RawProfileTarget`` purely from ``ABT_TARGET__<TARGET>__*`` env vars.

Fallback source for :func:`abt.profiles.load_profile` when no ``profiles.yaml``
target matches — a k8s Secret/ConfigMap can inject a full target this way with
no dynamic YAML file to generate. ``profiles.yaml`` always wins when it has the
requested target; see ``load_profile`` for the precedence rule.
"""

from __future__ import annotations

import os
from typing import Any

from abt.exceptions import ProfileError
from abt.profiles.loader import RawProfileTarget

_SCALAR_FIELDS = {"MODEL_ID", "REGION", "TEMPERATURE", "MAX_TOKENS", "TIMEOUT", "MAX_RETRIES"}
# Resolver only ever surfaces these for a providers-block entry (see
# CredentialResolver.resolve) — api_key/base_url are accepted by ProviderConfig
# but dropped there today for file-backed providers too, so we don't pretend to
# support them here.
_PROVIDER_FIELDS = {"TYPE", "MODEL_ID", "REGION"}


def _malformed(rest: str, target: str) -> ProfileError:
    return ProfileError(
        f"Malformed env var ABT_TARGET__{target.upper()}__{rest} for target {target!r}: "
        f"expected a scalar field ({', '.join(sorted(_SCALAR_FIELDS))}) or one of "
        "CREDENTIALS__<ns>__<field>, ENV__<key>, MODEL_KWARGS__<key>, PROVIDERS__<name>__<field>.",
        code="E_PROFILE_ENV_MALFORMED",
    )


def env_target_matches(target: str) -> dict[str, str]:
    """Return ``{tail: value}`` for every ``ABT_TARGET__<TARGET>__<tail>`` env var.

    The ``<TARGET>`` segment matches case-insensitively (``ABT_TARGET__dev__…`` and
    ``ABT_TARGET__DEV__…`` both match ``target="dev"``) since ``os.environ`` keys
    keep whatever case they were set with.
    """
    target_key = target.upper()
    prefix = "ABT_TARGET__"
    matches: dict[str, str] = {}
    for key, value in os.environ.items():
        if not key.startswith(prefix):
            continue
        seg_target, sep, tail = key[len(prefix) :].partition("__")
        if sep and seg_target.upper() == target_key:
            matches[tail] = value
    return matches


def load_target_from_env(target: str) -> RawProfileTarget | None:
    """Build a target from ``ABT_TARGET__<TARGET>__*`` env vars, or ``None`` if none are set.

    ``__`` is the only nesting delimiter — leaf keys keep their own single
    underscores untouched (``ENV__GITHUB_MCP_TOKEN`` -> ``env["GITHUB_MCP_TOKEN"]``).
    Section names (``CREDENTIALS``, ``ENV``, ``MODEL_KWARGS``, ``PROVIDERS``) and
    scalar field names must be uppercase, matching every other ``ABT_*`` env var in
    this codebase.
    """
    matches = env_target_matches(target)
    if not matches:
        return None

    output_block: dict[str, Any] = {}
    credentials: dict[str, dict[str, str]] = {}
    env_map: dict[str, str] = {}
    model_kwargs: dict[str, str] = {}
    providers_raw: dict[str, dict[str, str]] = {}

    for rest, value in matches.items():
        segments = rest.split("__")
        head = segments[0]
        if len(segments) == 1 and head in _SCALAR_FIELDS:
            output_block[head.lower()] = value
        elif head == "CREDENTIALS" and len(segments) == 3:
            credentials.setdefault(segments[1].lower(), {})[segments[2].lower()] = value
        elif head == "ENV" and len(segments) == 2:
            env_map[segments[1]] = value
        elif head == "MODEL_KWARGS" and len(segments) == 2:
            model_kwargs[segments[1].lower()] = value
        elif head == "PROVIDERS" and len(segments) == 3 and segments[2] in _PROVIDER_FIELDS:
            providers_raw.setdefault(segments[1].lower(), {})[segments[2].lower()] = value
        else:
            raise _malformed(rest, target)

    if credentials:
        output_block["credentials"] = credentials
    if env_map:
        output_block["env"] = env_map
    if model_kwargs:
        output_block["model_kwargs"] = model_kwargs
    if providers_raw:
        output_block["_providers_raw"] = providers_raw

    return RawProfileTarget(
        profile_name="<env>",
        target_name=target,
        output_block=output_block,
    )
