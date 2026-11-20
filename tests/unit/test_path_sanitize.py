"""Tests for ``abt.infra.io.path_sanitize``."""

from __future__ import annotations

import pytest

from abt.infra.io.path_sanitize import safe_path_segment, safe_unicode_filename_stem


@pytest.mark.parametrize(
    "value,expected",
    [
        ("simple", "simple"),
        ("a/b", "a_b"),
        ("..", "_"),
        (".", "_"),
        ("...foo", "foo"),
        (".hidden", "hidden"),
        ("", "_"),
    ],
)
def test_safe_path_segment(value, expected):
    assert safe_path_segment(value) == expected


def test_safe_unicode_filename_stem():
    assert safe_unicode_filename_stem("Hello 世界") == "Hello_世界"
    assert safe_unicode_filename_stem("") == "page"
    assert safe_unicode_filename_stem("___") == "___"
