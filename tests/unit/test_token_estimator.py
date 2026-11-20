"""Tests for abt.infra.token_estimator module."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
import tiktoken

from abt.infra.token_estimator import (
    _get_encoding,
    estimate_tokens,
)


class TestEstimateTokens:
    def test_empty_string_returns_zero(self) -> None:
        assert estimate_tokens("") == 0

    def test_single_word(self) -> None:
        result = estimate_tokens("hello")
        assert result == 1

    def test_sentence(self) -> None:
        text = "The quick brown fox jumps over the lazy dog."
        result = estimate_tokens(text)
        assert 8 <= result <= 12

    def test_code_snippet(self) -> None:
        code = "def estimate_tokens(text: str) -> int:\n    return len(text) // 4\n"
        result = estimate_tokens(code)
        assert result > 0
        assert result < len(code)

    def test_more_accurate_than_len_div_4(self) -> None:
        text = "Hello, world! This is a test of token estimation accuracy."
        tiktoken_result = estimate_tokens(text)
        naive_result = len(text) // 4
        assert 10 <= tiktoken_result <= 16
        assert tiktoken_result != naive_result

    def test_special_token_lookalikes_count_as_plain_text(self) -> None:
        """Model or tool output may contain ``<|endoftext|>``; tiktoken raises on it by default."""
        assert estimate_tokens("before <|endoftext|> after") > 3


class TestGetEncoding:
    def test_returns_encoding_object(self) -> None:
        enc = _get_encoding()
        assert enc is not None

    def test_encoding_is_cached(self) -> None:
        enc1 = _get_encoding()
        enc2 = _get_encoding()
        assert enc1 is enc2


class TestOfflineFallback:
    """The vocabulary download fails offline on a first run; estimates must not."""

    @pytest.fixture
    def offline(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
        attempts: list[int] = []

        def _fail(name: str) -> tiktoken.Encoding:
            attempts.append(1)
            raise ConnectionError("offline")

        _get_encoding.cache_clear()
        monkeypatch.setattr(tiktoken, "get_encoding", _fail)
        yield attempts
        _get_encoding.cache_clear()

    def test_falls_back_to_a_character_estimate(self, offline: list[int]) -> None:
        assert estimate_tokens("a" * 40) == 10
        assert estimate_tokens("abc") == 1

    def test_empty_string_is_still_zero(self, offline: list[int]) -> None:
        assert estimate_tokens("") == 0

    def test_tries_the_download_and_warns_once(self, offline: list[int], caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="abt"):
            for _ in range(3):
                estimate_tokens("hello world")
        assert len(offline) == 1
        warnings = [r for r in caplog.records if "TIKTOKEN_CACHE_DIR" in r.getMessage()]
        assert len(warnings) == 1
