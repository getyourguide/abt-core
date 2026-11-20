"""Shared judge model instances (connection reuse across judge calls)."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from abt.llm_providers import create_model
from abt.profiles.models import ProfileTarget

_pool: dict[tuple[str, str | None, float | None], Any] = {}
_pool_lock = threading.Lock()


def _profile_fingerprint(profile: ProfileTarget) -> str:
    # The whole resolved profile, so two targets with different credentials or provider settings never share a model.
    payload = json.dumps(profile.model_dump(mode="json"), sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def get_judge_model(
    profile: ProfileTarget,
    *,
    model_id: str | None,
    temperature: float | None,
) -> Any:
    """Return a cached chat model keyed by profile + model + temperature."""
    key = (_profile_fingerprint(profile), model_id, temperature)
    with _pool_lock:
        if key not in _pool:
            _extra = {"temperature": temperature} if temperature is not None else None
            _pool[key] = create_model(profile, model_id=model_id, extra_model_kwargs=_extra)
        return _pool[key]
