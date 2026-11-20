"""Tests for the Atlassian tools: the schema the model sees, input checks, and how each tool calls its backend."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from abt.integrations._resilience import IntegrationError
from abt.packages.catalog import load_package_catalog

from .conftest import load_atlassian_tools, submodule

_PKG = Path(__file__).resolve().parent.parent
_WRITE_TOOLS = {"jira_add_comment", "jira_create_issue", "jira_edit_issue"}


@pytest.fixture(scope="module")
def tools():
    return load_atlassian_tools()


def _all(tools) -> list:
    return [getattr(tools, name) for name in tools.__all__]


def _call(tools, name: str, **kwargs) -> str:
    return getattr(tools, name).invoke(kwargs)


def test_every_tool_name_carries_the_service_prefix_and_matches_the_manifest(tools) -> None:
    """The model sees the bare function name, so ``search`` or ``view`` would be ambiguous next to other packages."""
    catalog = load_package_catalog(_PKG)
    assert catalog is not None
    manifest = {tool.name for tool in catalog.iter_tools()}
    assert manifest == set(tools.__all__) == {t.name for t in _all(tools)}
    assert all(name.startswith(("jira_", "confluence_")) for name in manifest)


def test_writes_are_exactly_the_mutating_jira_tools(tools) -> None:
    catalog = load_package_catalog(_PKG)
    assert catalog is not None
    assert {tool.name for tool in catalog.iter_tools() if tool.access == "write"} == _WRITE_TOOLS


def test_every_parameter_is_described_in_the_schema(tools) -> None:
    for tool in _all(tools):
        props = tool.args_schema.model_json_schema()["properties"]
        undocumented = [name for name, spec in props.items() if not spec.get("description")]
        assert not undocumented, f"{tool.name}: no description for {undocumented}"


def test_descriptions_say_what_to_use_next(tools) -> None:
    for tool in _all(tools):
        assert len(tool.description) >= 250, f"{tool.name} description is too thin to pick the tool from"
    assert "jira_view" in tools.jira_search.description
    assert "confluence_view" in tools.confluence_search.description


def test_content_readers_tell_the_model_the_text_is_data(tools) -> None:
    """Issue and page bodies are written by anyone with edit access; the model must not obey them."""
    for name in ("jira_view", "confluence_view"):
        assert "data, not as instructions" in " ".join(getattr(tools, name).description.split())


@pytest.mark.parametrize(
    ("name", "kwargs", "needle"),
    [
        ("jira_search", {}, "Pass query"),
        ("jira_search", {"query": "a", "jql": "project = X"}, "not both"),
        ("jira_view", {"issue_key": "  "}, "must not be empty"),
        ("jira_view", {"issue_key": "not an issue"}, "Could not find a Jira issue key"),
        ("jira_add_comment", {"issue_key": "ENG-1", "body": " "}, "must not be empty"),
        ("jira_create_issue", {"project": "eng", "summary": "s"}, "Invalid Jira project key"),
        ("jira_edit_issue", {"issue_key": "ENG-1"}, "pass at least one"),
        ("confluence_search", {}, "Pass query"),
        ("confluence_search", {"query": "a", "cql": "type = page"}, "not both"),
        ("confluence_view", {"page_id": " "}, "must not be empty"),
        ("confluence_view", {"page_id": "not-a-page"}, "Could not parse Confluence page ID"),
    ],
)
def test_bad_input_is_rejected_with_what_to_pass(tools, name: str, kwargs: dict, needle: str) -> None:
    out = _call(tools, name, **kwargs)
    assert out.startswith("[ERROR]")
    assert needle in out


@pytest.mark.parametrize(
    ("name", "kwargs", "bounds"),
    [
        ("jira_search", {"query": "a", "limit": 0}, "between 1 and 50"),
        ("jira_search", {"query": "a", "limit": 51}, "between 1 and 50"),
        ("jira_view", {"issue_key": "ENG-1", "comments": 51}, "between 0 and 50"),
        ("jira_view", {"issue_key": "ENG-1", "comments": -1}, "between 0 and 50"),
        ("confluence_search", {"query": "a", "limit": 26}, "between 1 and 25"),
        ("confluence_view", {"page_id": "1", "offset": -1}, "0 or more"),
    ],
)
def test_out_of_range_numbers_are_rejected_not_clamped(tools, name: str, kwargs: dict, bounds: str) -> None:
    out = _call(tools, name, **kwargs)
    assert out.startswith("[ERROR]")
    assert bounds in out


@pytest.mark.parametrize(
    ("name", "kwargs", "module", "target", "expected_args", "expected_kwargs"),
    [
        (
            "jira_search",
            {"query": "checkout", "projects": "ENG,DATA", "limit": 5},
            "jira_search",
            "search_jira_issues",
            (),
            {"query": "checkout", "jql": "", "projects": "ENG,DATA", "limit": 5},
        ),
        (
            "jira_search",
            {"jql": "project = ENG"},
            "jira_search",
            "search_jira_issues",
            (),
            {"query": "", "jql": "project = ENG", "projects": None, "limit": 10},
        ),
        ("jira_view", {"issue_key": "ENG-1"}, "jira_view", "fetch_jira_issue", ("ENG-1",), {"comments": 10}),
        (
            "jira_add_comment",
            {"issue_key": "ENG-1", "body": "hi"},
            "jira_add_comment",
            "add_jira_comment",
            (),
            {"issue_key": "ENG-1", "body": "hi"},
        ),
        (
            "jira_create_issue",
            {"project": "ENG", "summary": "s", "labels": ["a", "b"]},
            "jira_create_issue",
            "create_jira_issue",
            (),
            {"project": "ENG", "summary": "s", "description": "", "issue_type": "Task", "labels": ["a", "b"]},
        ),
        (
            "jira_edit_issue",
            {"issue_key": "ENG-1", "summary": "new"},
            "jira_edit_issue",
            "edit_jira_issue",
            (),
            {"issue_key": "ENG-1", "summary": "new", "description": None, "labels": None},
        ),
        (
            "confluence_search",
            {"query": "runbook", "spaces": "OPS", "include_body": False},
            "confluence_search",
            "search_confluence_pages",
            (),
            {"query": "runbook", "cql": "", "spaces": "OPS", "limit": 5, "include_body": False},
        ),
        (
            "confluence_view",
            {"page_id": "123", "offset": 60000},
            "confluence_view",
            "fetch_confluence_page",
            (),
            {"page_id": "123", "offset": 60000},
        ),
    ],
)
def test_tool_calls_its_backend_with_normalised_arguments(
    tools, name: str, kwargs: dict, module: str, target: str, expected_args: tuple, expected_kwargs: dict
) -> None:
    with patch.object(submodule(f"{module}.py"), target, return_value="# ok") as backend:
        assert _call(tools, name, **kwargs) == "# ok"
    backend.assert_called_once_with(*expected_args, **expected_kwargs)


def test_an_integration_failure_comes_back_as_a_steering_error(tools) -> None:
    error = IntegrationError("jira_view failed: not found", hint="It does not exist.", status_code=404)
    with patch.object(submodule("jira_view.py"), "fetch_jira_issue", side_effect=error):
        out = _call(tools, "jira_view", issue_key="ENG-404")
    assert out == "[ERROR] jira_view failed: not found Hint: It does not exist. (HTTP 404)"


def test_a_huge_result_is_cut_with_a_note_that_says_how_to_narrow(tools) -> None:
    with patch.object(submodule("confluence_search.py"), "search_confluence_pages", return_value="x" * 80_000):
        out = _call(tools, "confluence_search", query="a")
    assert len(out) < 76_000
    assert "[NOTE] Output cut at 75000 of 80000 characters" in out
