"""Tests for shared agent YAML parsing helpers."""

from __future__ import annotations

import logging

import pytest

from abt.infra.yaml.yaml_helpers import iter_named_list_items, normalize_non_empty_str_list


def test_iter_named_list_items_string_and_mapping():
    items = ["alpha", {"alpha": {"x": 1}}]
    assert list(iter_named_list_items(items, kind="subagent")) == [
        ("alpha", {}),
        ("alpha", {"x": 1}),
    ]


def test_iter_named_list_items_empty():
    assert list(iter_named_list_items(None, kind="subagent")) == []
    assert list(iter_named_list_items([], kind="subagent")) == []


def test_iter_named_list_items_invalid_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="abt.infra.yaml.yaml_helpers"):
        assert list(iter_named_list_items([123, {"a": 1, "b": 2}], kind="subagent")) == []
    assert "Invalid subagent item" in caplog.text


def test_iter_named_list_items_single_key_dict():
    assert list(iter_named_list_items([{"hook": {}}], kind="subagent")) == [("hook", {})]


def test_normalize_non_empty_str_list_ok() -> None:
    assert normalize_non_empty_str_list(None, field_name="tags") == []
    assert normalize_non_empty_str_list([" a ", "b"], field_name="tags") == ["a", "b"]


def test_normalize_non_empty_str_list_errors() -> None:
    with pytest.raises(ValueError, match="tags must be a list"):
        normalize_non_empty_str_list("x", field_name="tags")
    with pytest.raises(ValueError, match="fld must contain"):
        normalize_non_empty_str_list(["ok", ""], field_name="fld")


def test_iter_named_list_items_non_dict_config_is_skipped(caplog):
    with caplog.at_level(logging.WARNING, logger="abt.infra.yaml.yaml_helpers"):
        out = list(iter_named_list_items([{"hook": "bad"}], kind="subagent"))
    assert out == []
    assert "Invalid subagent config for 'hook'" in caplog.text
