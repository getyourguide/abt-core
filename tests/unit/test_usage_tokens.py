"""Tests for cache-token extraction from LangChain usage_metadata."""

from __future__ import annotations

from abt.infra.llm.usage_tokens import cache_tokens_from_usage


def test_bedrock_converse_ephemeral_split():
    # langchain-aws 1.6.0: cacheDetails present → cache_creation zeroed, ephemerals carry write.
    usage = {
        "input_token_details": {
            "cache_read": 40,
            "cache_creation": 0,
            "ephemeral_5m_input_tokens": 25,
            "ephemeral_1h_input_tokens": 5,
        }
    }
    assert cache_tokens_from_usage(usage) == (40, 30)


def test_nested_cache_creation_key():
    usage = {"input_token_details": {"cache_read": 5, "cache_creation": 12}}
    assert cache_tokens_from_usage(usage) == (5, 12)


def test_top_level_fallback():
    usage = {"cache_read_input_tokens": 3, "cache_creation_input_tokens": 9}
    assert cache_tokens_from_usage(usage) == (3, 9)


def test_empty_and_none():
    assert cache_tokens_from_usage(None) == (0, 0)
    assert cache_tokens_from_usage({}) == (0, 0)
    assert cache_tokens_from_usage({"input_tokens": 10}) == (0, 0)


def test_non_int_values_coerced_safely():
    usage = {"input_token_details": {"cache_read": None, "cache_creation": "bad"}}
    assert cache_tokens_from_usage(usage) == (0, 0)
