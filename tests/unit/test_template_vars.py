"""Unit tests for :mod:`abt.template_vars`."""

from __future__ import annotations

import pytest

from abt.template_vars import parse_template_vars


def test_parse_template_vars_empty() -> None:
    assert parse_template_vars(None) == {}
    assert parse_template_vars("") == {}
    assert parse_template_vars("   ") == {}


def test_parse_template_vars_parses_yaml_dict() -> None:
    assert parse_template_vars("{ticket_id: DATA-123}") == {"ticket_id": "DATA-123"}


def test_parse_template_vars_invalid_yaml_raises() -> None:
    with pytest.raises(ValueError, match="Invalid YAML"):
        parse_template_vars("{unclosed")


def test_parse_template_vars_non_dict_raises() -> None:
    with pytest.raises(ValueError, match="dictionary"):
        parse_template_vars("[1, 2]")
