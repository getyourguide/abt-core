"""``jira_edit_issue`` tool."""

from __future__ import annotations

from abt.integrations.atlassian.jira_write import edit_jira_issue
from langchain_core.tools import tool

from ._common import run


@tool(parse_docstring=True)
def jira_edit_issue(
    issue_key: str,
    summary: str = "",
    description: str = "",
    labels: list[str] | None = None,
) -> str:
    """Change the summary, description or labels of an existing Jira issue; fields you leave empty are not touched.

    Description and labels REPLACE the current value, they do not append: call jira_view first and send
    the merged text or list if you mean to add. The description is Jira wiki markup, not Markdown. This does
    not change status, assignee or priority, and it cannot clear the labels or the description.

    Args:
        issue_key: Issue key such as ENG-123, or a URL containing /browse/ENG-123.
        summary: New one-line title. Leave empty to keep the current one.
        description: New full body in wiki markup. Leave empty to keep the current one.
        labels: The complete new label list. A label must not contain spaces. Leave empty to keep the current labels.
    """
    return run(
        # An LLM that skips an optional argument sends the empty default, so empty means "leave as is" here.
        lambda: edit_jira_issue(
            issue_key=issue_key, summary=summary or None, description=description or None, labels=labels or None
        ),
    )
