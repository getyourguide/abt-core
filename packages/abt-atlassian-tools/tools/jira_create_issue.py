"""``jira_create_issue`` tool."""

from __future__ import annotations

from abt.integrations.atlassian.jira_write import create_jira_issue
from langchain_core.tools import tool

from ._common import run


@tool(parse_docstring=True)
def jira_create_issue(
    project: str,
    summary: str,
    description: str = "",
    issue_type: str = "Task",
    labels: list[str] | None = None,
) -> str:
    """Create a Jira issue and return its key and URL.

    Before creating, check the issue does not already exist: jira_search by summary, or jira_view if a
    key was mentioned. A tool error is not evidence of absence: a 401, 403, 404 or timeout means you could
    not read the issue, not that it is missing, and a duplicate splits the audit trail. The description is
    Jira wiki markup, not Markdown (`h3. Title`, `*bold*`, `{code}…{code}`). This sets only project,
    type, summary, description and labels; assignee and priority are left to the project's defaults.

    Args:
        project: Project key such as ENG.
        summary: One-line issue title.
        description: Issue body in wiki markup. Leave empty for none.
        issue_type: Issue-type name exactly as the project defines it, such as Task or Bug. A name the project lacks fails with an error naming the field.
        labels: Labels to set. A label must not contain spaces. Leave empty for none.
    """
    return run(
        lambda: create_jira_issue(
            project=project, summary=summary, description=description, issue_type=issue_type, labels=labels
        ),
    )
