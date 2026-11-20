"""``jira_search`` tool."""

from __future__ import annotations

from abt.integrations.atlassian.search import search_jira_issues
from langchain_core.tools import tool

from ._common import out_of_range, run


@tool(parse_docstring=True)
def jira_search(query: str = "", jql: str = "", projects: str = "", limit: int = 10) -> str:
    """Find Jira issues by keywords or by a JQL filter.

    Use query for a topic ("checkout timeout"): it matches summary, description and comments. Use jql
    when you know field conditions, for example `project = ENG AND status = "In Progress" AND assignee =
    currentUser() ORDER BY updated DESC`. Pass query or jql, not both. A query lists the most recently
    updated first; a jql lists in the order it states, so add ORDER BY. Jira Cloud refuses a JQL with no
    restriction such as a project, assignee or updated window. Each hit shows key, URL, status, priority,
    assignee and the first 600 characters of the description; call jira_view with the key for the full
    description, links and comments. When more issues match than limit, the output says so; narrow the
    search instead of raising limit.

    Args:
        query: Short keywords, not a whole paragraph. Leave empty when passing jql.
        jql: A complete JQL statement. Leave empty when passing query.
        projects: Comma-separated project keys such as ENG,DATA that restrict query. Not used with jql.
        limit: Maximum issues to return, 1-50.
    """
    if err := out_of_range("limit", limit, 1, 50):
        return err
    return run(
        lambda: search_jira_issues(query=query, jql=jql, projects=projects or None, limit=limit),
    )
