"""Tests for ``abt.integrations.databricks.notebooks``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from abt.integrations.databricks.notebooks import format_notebook_list_markdown, list_workspace_notebooks


def test_list_workspace_notebooks() -> None:
    obj = MagicMock()
    obj.path = "/Users/alice/notebook"
    obj.object_type = MagicMock(value="NOTEBOOK")
    obj.language = MagicMock(value="PYTHON")

    mock_client = MagicMock()
    mock_client.workspace.list.return_value = [obj]

    with patch(
        "abt.integrations.databricks.notebooks.get_databricks_client",
        return_value=mock_client,
    ):
        items, more = list_workspace_notebooks("/Users/alice", limit=10)

    assert len(items) == 1
    assert more is False
    assert items[0]["path"] == "/Users/alice/notebook"
    md = format_notebook_list_markdown(items, path="/Users/alice")
    assert "/Users/alice/notebook" in md


def test_page_source_returns_a_short_notebook_whole() -> None:
    from abt.integrations.databricks.notebooks import page_source

    assert page_source("a\nb", 1) == ("a\nb", None)


def test_page_source_pages_a_long_notebook_without_losing_lines() -> None:
    """A long notebook has nothing to filter, so it must be readable to the end in pages."""
    from abt.integrations.databricks import notebooks

    lines = [f"line-{i:05d}" + "x" * 90 for i in range(1, 2001)]
    text = "\n".join(lines)
    seen: list[str] = []
    start = 1
    while True:
        chunk, note = notebooks.page_source(text, start)
        seen.extend(chunk.splitlines())
        assert len(chunk) <= notebooks._SOURCE_PAGE_CHARS + 200
        if note is None or "start_line=" not in note:
            break
        start = int(note.rsplit("start_line=", 1)[1].split(" ")[0])
    assert seen == lines


def test_page_source_rejects_a_start_line_past_the_end() -> None:
    import pytest

    from abt.integrations.databricks.notebooks import page_source

    with pytest.raises(ValueError, match="between 1 and 2"):
        page_source("a\nb", 3)


def test_page_source_cuts_a_line_longer_than_a_page_and_says_so() -> None:
    """A minified one-line notebook used to bypass the page budget and be cut silently by the response cap."""
    from abt.integrations.databricks.notebooks import page_source

    text = "import x\n" + "y" * 200_000 + "\nprint(1)"
    page, note = page_source(text, 1)
    assert len(page) < 60_000
    assert "characters of this line cut" in page
    assert note is not None
    assert "1 line(s) longer than 10,000 characters are shown cut" in note

    only_line, only_note = page_source("z" * 200_000, 1)
    assert len(only_line) < 60_000
    assert only_note == "1 line(s) longer than 10,000 characters are shown cut."
