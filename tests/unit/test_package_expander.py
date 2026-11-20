"""Unit tests for package tool spec expansion and write gating."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.packages.catalog import load_package_catalog
from abt.packages.config import package_project_config_from_dict
from abt.packages.expander import PackageToolExpander, bare_package_tool_spec_error, package_spec_error

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def databricks_catalog():
    root = REPO_ROOT / "packages" / "abt-databricks-tools"
    catalog = load_package_catalog(root)
    assert catalog is not None
    return catalog


@pytest.fixture
def git_catalog():
    catalog = load_package_catalog(REPO_ROOT / "packages" / "abt-git-tools")
    assert catalog is not None
    return catalog


@pytest.fixture
def gh_catalog():
    catalog = load_package_catalog(REPO_ROOT / "packages" / "abt-gh-tools")
    assert catalog is not None
    return catalog


def test_individual_tool_spec_resolves(databricks_catalog) -> None:
    expander = PackageToolExpander({"databricks": databricks_catalog}, {})
    result = expander.expand_spec("databricks__databricks_run_get")
    assert result.registry_tools == ["databricks_run_get"]
    assert not result.blocked_write_specs
    assert not result.invalid_specs


def test_component_name_is_unknown_tool(databricks_catalog) -> None:
    error = package_spec_error("databricks__jobs", databricks_catalog)
    assert error is not None
    assert "Unknown package tool" in error


def test_three_part_spec_is_invalid(databricks_catalog) -> None:
    # With __ separator split on first __ only, extra __ in tool name = unknown tool
    for spec in ("databricks__jobs__write", "databricks__jobs__foo"):
        error = package_spec_error(spec, databricks_catalog)
        assert error is not None
        assert "Unknown package tool" in error


def test_unknown_bundle_specs_are_invalid(databricks_catalog) -> None:
    for spec in ("databricks__write", "databricks__read"):
        error = package_spec_error(spec, databricks_catalog)
        assert error is not None
        assert "Unknown package tool" in error


def test_git_read_group_is_unknown_tool(git_catalog) -> None:
    error = package_spec_error("git__read", git_catalog)
    assert error is not None
    assert "Unknown package tool" in error


def test_git_write_group_is_unknown_tool(git_catalog) -> None:
    error = package_spec_error("git__write", git_catalog)
    assert error is not None
    assert "Unknown package tool" in error


def test_wildcard_spec_is_valid(databricks_catalog) -> None:
    assert package_spec_error("databricks__*", databricks_catalog) is None


def test_wildcard_excludes_write_tools_by_default(databricks_catalog) -> None:
    expander = PackageToolExpander({"databricks": databricks_catalog}, {})
    result = expander.expand_spec("databricks__*")
    assert result.registry_tools
    assert "databricks_run_get" in result.registry_tools
    assert "databricks_run_cancel" not in result.registry_tools
    assert "databricks_job_run_now" not in result.registry_tools
    assert not result.blocked_write_specs
    assert not result.invalid_specs


def test_wildcard_includes_write_tools_when_allowed(databricks_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": True,
            "components": {"jobs": {"allow_writes": True}},
        }
    )
    expander = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = expander.expand_spec("databricks__*")
    assert "databricks_run_cancel" in result.registry_tools
    assert "databricks_job_run_now" in result.registry_tools
    assert not result.blocked_write_specs


def test_wildcard_respects_component_write_overrides(databricks_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": False,
            "components": {"jobs": {"allow_writes": True}},
        }
    )
    expander = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = expander.expand_spec("databricks__*")
    assert "databricks_run_cancel" in result.registry_tools
    assert not result.blocked_write_specs


def test_wildcard_respects_disabled_components(databricks_catalog) -> None:
    cfg = package_project_config_from_dict({"disabled_components": ["sql"]})
    expander = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = expander.expand_spec("databricks__*")
    assert "databricks_run_get" in result.registry_tools
    assert "databricks_warehouse_list" not in result.registry_tools


def test_wildcard_and_explicit_spec_dedupe(databricks_catalog) -> None:
    expander = PackageToolExpander({"databricks": databricks_catalog}, {})
    result = expander.expand_specs(["databricks__*", "databricks__databricks_run_get"])
    assert result.registry_tools.count("databricks_run_get") == 1


def test_explicit_write_still_blocked_when_wildcard_present(databricks_catalog) -> None:
    expander = PackageToolExpander({"databricks": databricks_catalog}, {})
    result = expander.expand_specs(["databricks__*", "databricks__databricks_run_cancel"])
    assert "databricks_run_cancel" not in result.registry_tools
    assert result.blocked_write_specs == ["databricks__databricks_run_cancel"]


def test_write_tool_respects_component_allow_override(databricks_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": False,
            "components": {"jobs": {"allow_writes": True}},
        }
    )
    expander = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = expander.expand_spec("databricks__databricks_run_cancel")
    assert "databricks_run_cancel" in result.registry_tools


def test_write_tool_blocked_when_component_denies(databricks_catalog) -> None:
    expander = PackageToolExpander({"databricks": databricks_catalog}, {})
    result = expander.expand_spec("databricks__databricks_run_cancel")
    assert not result.registry_tools
    assert result.blocked_write_specs == ["databricks__databricks_run_cancel"]


def test_component_deny_writes_overrides_package_allow(databricks_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": True,
            "components": {"jobs": {"allow_writes": False}},
        }
    )
    expander = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = expander.expand_spec("databricks__databricks_run_cancel")
    assert "databricks_run_cancel" not in result.registry_tools
    assert result.blocked_write_specs == ["databricks__databricks_run_cancel"]


def test_wildcard_component_deny_overrides_package_allow(databricks_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": True,
            "components": {"jobs": {"allow_writes": False}},
        }
    )
    expander = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = expander.expand_spec("databricks__*")
    assert "databricks_run_get" in result.registry_tools
    assert "databricks_run_cancel" not in result.registry_tools
    assert "databricks_job_run_now" not in result.registry_tools
    assert not result.blocked_write_specs


def test_git_write_tool_blocked_by_default(git_catalog) -> None:
    expander = PackageToolExpander({"git": git_catalog}, {})
    result = expander.expand_spec("git__git_push")
    assert not result.registry_tools
    assert result.blocked_write_specs == ["git__git_push"]


def test_git_write_tool_respects_component_overrides(git_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": False,
            "components": {"write": {"allow_writes": True}},
        }
    )
    expander = PackageToolExpander({"git": git_catalog}, {git_catalog.package_id: cfg})
    result = expander.expand_spec("git__git_push")
    assert "git_push" in result.registry_tools
    assert not result.blocked_write_specs


def test_gh_write_tool_respects_component_overrides(gh_catalog) -> None:
    cfg = package_project_config_from_dict(
        {
            "allow_writes": False,
            "components": {"pull_requests": {"allow_writes": True}},
        }
    )
    expander = PackageToolExpander({"gh": gh_catalog}, {gh_catalog.package_id: cfg})
    result = expander.expand_spec("gh__gh_pr_create")
    assert "gh_pr_create" in result.registry_tools
    assert not result.blocked_write_specs


def test_git_shorthand_resolves_short_names(git_catalog) -> None:
    expander = PackageToolExpander({"git": git_catalog}, {})
    result = expander.expand_spec("git__git_clone")
    assert result.registry_tools == ["git_clone"]


def test_gh_shorthand_resolves_short_names(gh_catalog) -> None:
    expander = PackageToolExpander({"gh": gh_catalog}, {})
    result = expander.expand_spec("gh__gh_run_view")
    assert result.registry_tools == ["gh_run_view"]


def test_bare_package_tool_name_is_rejected(databricks_catalog) -> None:
    error = bare_package_tool_spec_error("databricks_run_get", {"databricks": databricks_catalog})
    assert error is not None
    assert "databricks__databricks_run_get" in error


def test_bare_write_tool_name_is_rejected(git_catalog) -> None:
    error = bare_package_tool_spec_error("git_push", {"git": git_catalog})
    assert error is not None
    assert "git__git_push" in error


def test_unknown_bare_name_is_allowed(git_catalog) -> None:
    assert bare_package_tool_spec_error("my_custom_tool", {"git": git_catalog}) is None


def test_sql_execution_needs_the_statements_component_to_allow_writes(databricks_catalog) -> None:
    """``databricks_query_execute`` runs any statement the credential allows, so ``databricks__*`` must not include it."""
    default = PackageToolExpander({"databricks": databricks_catalog}, {}).expand_spec("databricks__*")
    assert "databricks_query_execute" not in default.registry_tools
    assert "databricks_query_history_list" in default.registry_tools

    cfg = package_project_config_from_dict({"components": {"statements": {"allow_writes": True}}})
    opted_in = PackageToolExpander({"databricks": databricks_catalog}, {databricks_catalog.package_id: cfg})
    result = opted_in.expand_spec("databricks__*")
    assert "databricks_query_execute" in result.registry_tools
    assert "databricks_run_cancel" not in result.registry_tools

    blocked = PackageToolExpander({"databricks": databricks_catalog}, {}).expand_spec(
        "databricks__databricks_query_execute"
    )
    assert blocked.blocked_write_specs == ["databricks__databricks_query_execute"]
