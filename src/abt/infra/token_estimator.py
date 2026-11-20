"""Local token estimation using tiktoken (cl100k_base encoding).

Provides ~90-95% accuracy for Claude models. tiktoken downloads the vocabulary once (into
``TIKTOKEN_CACHE_DIR``, default ``$TMPDIR/data-gym-cache``); when that fails, for example offline on a
first run, estimates fall back to ``len(text) / 4`` so no command depends on the network.
"""

from __future__ import annotations

import math
from functools import lru_cache

import tiktoken

from abt.log import get_logger

logger = get_logger(__name__)

# Rough characters per token for English prose and code under cl100k_base.
_CHARS_PER_TOKEN = 4


@lru_cache(maxsize=1)
def _get_encoding() -> tiktoken.Encoding | None:
    # lru_cache keeps the None, so an offline run tries the download once and warns once.
    try:
        return tiktoken.get_encoding("cl100k_base")
    except Exception as exc:
        logger.warning(
            "tiktoken could not load its cl100k_base vocabulary (%s). Token counts fall back to a "
            "characters/%d estimate. Connect once to cache it, or set TIKTOKEN_CACHE_DIR to a directory "
            "that already holds it.",
            type(exc).__name__,
            _CHARS_PER_TOKEN,
        )
        return None


def estimate_tokens(text: str) -> int:
    """Estimate token count for a string using tiktoken cl100k_base.

    Special-token look-alikes (``<|endoftext|>``) in model or tool output count as plain text:
    tiktoken's default is to raise on them, which would fail the run being measured.
    """
    if not text:
        return 0
    encoding = _get_encoding()
    if encoding is None:
        return math.ceil(len(text) / _CHARS_PER_TOKEN)
    return len(encoding.encode(text, disallowed_special=()))
