"""``confluence_search`` tool."""

from __future__ import annotations

from abt.integrations.atlassian.search import search_confluence_pages
from langchain_core.tools import tool

from ._common import out_of_range, run


@tool(parse_docstring=True)
def confluence_search(
    query: str = "", cql: str = "", spaces: str = "", limit: int = 5, include_body: bool = True
) -> str:
    """Find Confluence pages by keywords or by a CQL filter.

    Use query for a topic ("incident runbook"); use cql when you know conditions such as a label, ancestor
    or date, for example `type = page AND label = "runbook" AND lastmodified >= now("-30d")`. Pass query or
    cql, not both. A query lists the most recently modified first; a cql lists in the order it states, so add
    ORDER BY. Each hit shows title, URL, space, last-modified date and an excerpt of up to 800
    characters; call confluence_view with the URL to read the whole page. When more pages match than
    limit, the output says so; narrow the search instead of raising limit.

    Args:
        query: Short keywords, not a whole paragraph. Leave empty when passing cql.
        cql: A complete CQL statement. Leave empty when passing query.
        spaces: Comma-separated space keys as shown in the space URL, such as Engineering,OPS. Restricts query. Not used with cql.
        limit: Maximum pages to return, 1-25.
        include_body: Include the excerpt. Set false for a compact list of titles and URLs.
    """
    if err := out_of_range("limit", limit, 1, 25):
        return err
    return run(
        lambda: search_confluence_pages(
            query=query, cql=cql, spaces=spaces or None, limit=limit, include_body=include_body
        ),
    )
