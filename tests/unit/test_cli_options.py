"""Unit tests for CLI option helpers."""

from __future__ import annotations

import click
import pytest

from abt.cli._options import parse_cli_template_vars


def test_parse_cli_template_vars_parses_yaml_dict() -> None:
    assert parse_cli_template_vars("{ticket_id: DATA-123}") == {"ticket_id": "DATA-123"}


def test_parse_cli_template_vars_invalid_yaml_raises_bad_parameter() -> None:
    with pytest.raises(click.BadParameter, match="(?i)invalid yaml/json for --vars"):
        parse_cli_template_vars("{ticket_id: [oops}")


def test_parse_cli_template_vars_non_dict_raises_bad_parameter() -> None:
    with pytest.raises(click.BadParameter, match="--vars must be"):
        parse_cli_template_vars("[1, 2, 3]")


@pytest.mark.parametrize("value", [None, "", "   "])
def test_parse_cli_template_vars_blank_returns_empty(value: str | None) -> None:
    assert parse_cli_template_vars(value) == {}


def test_parse_cli_template_vars_json_dict() -> None:
    assert parse_cli_template_vars('{"env": "prod", "count": 5}') == {"env": "prod", "count": 5}
