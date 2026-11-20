"""``jira_add_comment`` tool."""

from __future__ import annotations

from abt.integrations.atlassian.jira_write import add_jira_comment
from langchain_core.tools import tool

from ._common import run


@tool(parse_docstring=True)
def jira_add_comment(issue_key: str, body: str) -> str:
    """Add a comment to a Jira issue. This is visible to everyone who can see the issue and cannot be undone here.

    The body is Jira wiki markup, not Markdown: `[~accountid:5f8…]` mentions a user and notifies them (get
    the id from jira_view, which shows it beside each person), `h3. Title` is a heading, `*bold*` is bold,
    `[label|https://example.com]` is a link and `{code}…{code}` is a code block. A Markdown
    `[label](url)` renders as literal text. To read earlier comments first, call jira_view.

    Args:
        issue_key: Issue key such as ENG-123, or a URL containing /browse/ENG-123.
        body: Comment text in wiki markup.
    """
    return run(lambda: add_jira_comment(issue_key=issue_key, body=body))
