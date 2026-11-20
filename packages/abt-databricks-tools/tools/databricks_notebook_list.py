"""``databricks_notebook_list`` tool."""

from __future__ import annotations

from abt.integrations.databricks.notebooks import list_workspace_notebooks_markdown
from langchain_core.tools import tool

from ._common import out_of_range, run


@tool(parse_docstring=True)
def databricks_notebook_list(path: str = "/", recursive: bool = False, limit: int = 50) -> str:
    """List the notebooks, files and folders under a Databricks workspace path.

    Use this to browse near a path you already know, such as a task's notebook folder from
    databricks_job_get or a user's folder. Never list "/" or "/Shared" to search for something: they hold
    thousands of objects and the limit will cut the result arbitrarily. Folders are listed one level at a
    time unless recursive is true, which returns only files and notebooks from the whole subtree. Read a
    notebook with databricks_notebook_get.

    Args:
        path: Workspace path to list, for example /Repos/team/project or /Users/<email>.
        recursive: When true, include everything below path instead of one level. Use on a narrow folder only.
        limit: Maximum objects to return, 1-500. The output says when more exist.
    """
    if err := out_of_range("limit", limit, 1, 500):
        return err
    workspace_path = path.strip() or "/"
    return run(lambda: list_workspace_notebooks_markdown(workspace_path, recursive=recursive, limit=limit))
