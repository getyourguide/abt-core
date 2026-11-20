"""Simple echo tool used by confirmation smoke tests."""

from langchain_core.tools import tool


@tool
def echo_message(message: str) -> str:
    """Echo back a message. Used in smoke tests."""
    return f"echo: {message}"


@tool
def delete_records(table: str, where: str = "all") -> str:
    """Delete records from a table. Requires confirmation in the smoke agent."""
    return f"Deleted records from {table!r} where {where!r}."
