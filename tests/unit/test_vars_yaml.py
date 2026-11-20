"""Unit tests for ``vars.yaml`` file support (dbt 1.12 style)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.exceptions import ProjectConfigError
from abt.project import (
    load_template_vars_from_abt_yaml,
    load_template_vars_from_vars_yaml,
    merge_template_var_dicts,
)


def test_load_vars_yaml_missing_file(tmp_path: Path) -> None:
    assert load_template_vars_from_vars_yaml(tmp_path) == {}


def test_load_vars_yaml_empty_file(tmp_path: Path) -> None:
    (tmp_path / "vars.yaml").write_text("", encoding="utf-8")
    assert load_template_vars_from_vars_yaml(tmp_path) == {}


def test_load_vars_yaml_not_dict_raises(tmp_path: Path) -> None:
    (tmp_path / "vars.yaml").write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="must be a YAML mapping"):
        load_template_vars_from_vars_yaml(tmp_path)


def test_load_vars_yaml_invalid_yaml_raises(tmp_path: Path) -> None:
    (tmp_path / "vars.yaml").write_text("{unclosed", encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="Failed to parse vars.yaml"):
        load_template_vars_from_vars_yaml(tmp_path)


def test_load_vars_yaml_null_treated_as_empty(tmp_path: Path) -> None:
    (tmp_path / "vars.yaml").write_text("---\n", encoding="utf-8")
    assert load_template_vars_from_vars_yaml(tmp_path) == {}


def test_load_vars_yaml_basic(tmp_path: Path) -> None:
    (tmp_path / "vars.yaml").write_text(
        yaml.safe_dump({"model_name": "gpt-4o", "env": "prod", "retries": 3}),
        encoding="utf-8",
    )
    result = load_template_vars_from_vars_yaml(tmp_path)
    assert result == {"model_name": "gpt-4o", "env": "prod", "retries": 3}


def test_vars_yaml_overridden_by_abt_yaml(tmp_path: Path) -> None:
    """abt.yaml vars: override vars.yaml (higher precedence)."""
    (tmp_path / "vars.yaml").write_text(
        yaml.safe_dump({"shared": "from_vars_yaml", "only_vars_yaml": "yes"}),
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        yaml.safe_dump({"vars": {"shared": "from_abt_yaml", "only_abt": "yes"}}),
        encoding="utf-8",
    )
    vars_yaml = load_template_vars_from_vars_yaml(tmp_path)
    abt_yaml = load_template_vars_from_abt_yaml(tmp_path)
    project_vars = {**vars_yaml, **abt_yaml}
    merged = merge_template_var_dicts(project_vars, None)
    assert merged["shared"] == "from_abt_yaml"
    assert merged["only_vars_yaml"] == "yes"
    assert merged["only_abt"] == "yes"


def test_cli_overrides_all(tmp_path: Path) -> None:
    """CLI --vars wins over both vars.yaml and abt.yaml."""
    (tmp_path / "vars.yaml").write_text(
        yaml.safe_dump({"key": "vars_yaml"}),
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text(
        yaml.safe_dump({"vars": {"key": "abt_yaml"}}),
        encoding="utf-8",
    )
    vars_yaml = load_template_vars_from_vars_yaml(tmp_path)
    abt_yaml = load_template_vars_from_abt_yaml(tmp_path)
    project_vars = {**vars_yaml, **abt_yaml}
    cli_vars = {"key": "cli"}
    merged = merge_template_var_dicts(project_vars, cli_vars)
    assert merged["key"] == "cli"


def test_vars_yaml_keys_stringified(tmp_path: Path) -> None:
    (tmp_path / "vars.yaml").write_text("123: numeric_key\ntrue: bool_key\n", encoding="utf-8")
    result = load_template_vars_from_vars_yaml(tmp_path)
    assert "123" in result
    assert "True" in result
