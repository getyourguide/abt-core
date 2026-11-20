"""Robust extraction of prompt-cache token counts from LangChain ``usage_metadata``.

LangChain's ``UsageMetadata`` nests cache counts under ``input_token_details``
(``cache_read`` / ``cache_creation``), not at the top level. Since
langchain-aws 1.6.0, Bedrock Converse also splits cache-*write* tokens into
per-TTL keys ``ephemeral_5m_input_tokens`` / ``ephemeral_1h_input_tokens`` and
**zeroes** ``cache_creation`` whenever those are present (see
``langchain_aws.chat_models.bedrock_converse._extract_usage_metadata``). Reading
only ``cache_creation`` therefore undercounts cache-write tokens to 0 for cached
Bedrock calls, which silently corrupts the ``[TOKEN_AUDIT]`` log line.

This helper reads the canonical nested location, sums the per-TTL keys (which
are mutually exclusive with ``cache_creation`` by construction, so summing is
always correct), and falls back to top-level / raw-Anthropic key names.
"""

from __future__ import annotations

from typing import Any

# Per-TTL cache-write keys introduced by langchain-aws 1.6.0 (Bedrock Converse).
_EPHEMERAL_WRITE_KEYS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _as_int(value: Any) -> int:
    try:
        return int(value) if value else 0
    except (TypeError, ValueError):
        return 0


def cache_tokens_from_usage(usage: Any) -> tuple[int, int]:
    """Return ``(cache_read_tokens, cache_write_tokens)`` from a ``usage_metadata``.

    Accepts a dict-like ``usage_metadata`` (LangChain ``UsageMetadata``) or
    ``None``. Looks in ``input_token_details`` first, then top-level fallbacks.
    """
    if not usage:
        return 0, 0
    details = usage.get("input_token_details") if hasattr(usage, "get") else None
    if not isinstance(details, dict):
        details = {}

    # cache_read: nested canonical key, then top-level fallbacks.
    cache_read = (
        _as_int(details.get("cache_read"))
        or _as_int(usage.get("cache_read_input_tokens"))
        or _as_int(usage.get("cache_read"))
    )

    # cache_write: nested cache_creation + per-TTL ephemerals (mutually exclusive),
    # then top-level fallbacks.
    cache_write = _as_int(details.get("cache_creation")) + sum(_as_int(details.get(k)) for k in _EPHEMERAL_WRITE_KEYS)
    if not cache_write:
        cache_write = _as_int(usage.get("cache_creation_input_tokens")) or _as_int(usage.get("cache_creation"))

    return cache_read, cache_write


def _demo() -> None:
    """Self-check covering the langchain-aws 1.6.0 per-TTL split and fallbacks."""
    # Bedrock Converse with cacheDetails: cache_creation zeroed, ephemerals carry write tokens.
    u1 = {
        "input_tokens": 100,
        "input_token_details": {"cache_read": 40, "cache_creation": 0, "ephemeral_5m_input_tokens": 25},
    }
    assert cache_tokens_from_usage(u1) == (40, 25), cache_tokens_from_usage(u1)

    # 5m + 1h split sums together.
    u2 = {"input_token_details": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 7}}
    assert cache_tokens_from_usage(u2) == (0, 17), cache_tokens_from_usage(u2)

    # Pre-1.6.0 / no cacheDetails: cache_creation carries the write tokens.
    u3 = {"input_token_details": {"cache_read": 5, "cache_creation": 12}}
    assert cache_tokens_from_usage(u3) == (5, 12), cache_tokens_from_usage(u3)

    # Top-level / raw-anthropic fallback (flattened shapes).
    u4 = {"cache_read_input_tokens": 3, "cache_creation_input_tokens": 9}
    assert cache_tokens_from_usage(u4) == (3, 9), cache_tokens_from_usage(u4)

    # Empty / None.
    assert cache_tokens_from_usage(None) == (0, 0)
    assert cache_tokens_from_usage({}) == (0, 0)
    print("ok")


if __name__ == "__main__":
    _demo()
