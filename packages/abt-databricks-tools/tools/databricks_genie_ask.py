"""``databricks_genie_ask`` tool."""

from __future__ import annotations

from abt.integrations._timeout import package_request_timeout_seconds
from abt.integrations.databricks.genie import _DEFAULT_POLL_TIMEOUT_SECONDS, ask_genie_markdown
from langchain_core.tools import tool

from ._common import bad_timeout, blank, run


@tool(parse_docstring=True)
def databricks_genie_ask(question: str, conversation_id: str = "", poll_timeout_seconds: float | None = None) -> str:
    """Ask Databricks Genie One a business or data question in plain language and get a grounded answer.

    Genie searches the workspace's governed data, writes and runs SQL itself, and answers with the
    sources it used and an Explore-in-Databricks link. Use it first for questions like "what was net
    revenue in August" when you do not know which table holds the number. It returns the answer, the
    conversation_id to pass back for follow-up questions, and the result table of each query it ran. It
    blocks until Genie finishes. Treat its numbers as a lead and confirm important figures with
    databricks_query_execute against the SQL it shows. It is read-only and requires the workspace's Managed
    MCP Servers preview; a 403 or 404 error says so.

    Args:
        question: The question in plain language with absolute dates, for example "What was net revenue in August 2026?".
        conversation_id: conversation_id from an earlier databricks_genie_ask result, to ask a follow-up in the same conversation. Leave empty to start a new one.
        poll_timeout_seconds: Seconds to wait for Genie to finish, 1-900; default 300, changeable deployment-wide with DATABRICKS_GENIE_ASK_REQUEST_TIMEOUT.
    """
    if err := blank("question", question, "Ask in plain language."):
        return err
    if err := bad_timeout(poll_timeout_seconds):
        return err
    timeout = (
        poll_timeout_seconds
        if poll_timeout_seconds is not None
        else package_request_timeout_seconds(env_prefix="DATABRICKS_GENIE_ASK", default=_DEFAULT_POLL_TIMEOUT_SECONDS)
    )
    return run(
        lambda: ask_genie_markdown(
            question.strip(), conversation_id=conversation_id.strip() or None, poll_timeout_seconds=timeout
        )
    )
