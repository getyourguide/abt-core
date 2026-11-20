"""Tests for ``abt.integrations.atlassian.markdown`` (Confluence rendered HTML to Markdown)."""

from __future__ import annotations

import pytest

from abt.integrations.atlassian.markdown import html_to_markdown

_BASE = "https://x.atlassian.net"


def test_headings_and_paragraphs_keep_their_level_and_separation() -> None:
    assert html_to_markdown("<h1>Title</h1><p>one</p><h3>Sub</h3><p>two</p>") == "# Title\n\none\n\n### Sub\n\ntwo"


def test_inline_text_runs_between_blocks_become_their_own_paragraph() -> None:
    assert html_to_markdown("loose<p>block</p>tail") == "loose\n\nblock\n\ntail"


def test_inline_emphasis_code_and_line_breaks() -> None:
    out = html_to_markdown("<p>a <strong>bold</strong> <em>it</em> <code>x = 1</code><br/>next</p>")
    assert out == "a **bold** *it* `x = 1`\nnext"


def test_nested_and_ordered_lists_keep_their_hierarchy() -> None:
    html = "<ul><li>top<ul><li>child</li></ul></li><li>second</li></ul><ol><li>a</li><li>b</li></ol>"
    assert html_to_markdown(html) == "- top\n  - child\n- second\n\n1. a\n2. b"


def test_a_table_becomes_a_markdown_table_with_a_header_rule() -> None:
    html = "<table><thead><tr><th>Name</th><th>Team</th></tr></thead><tbody><tr><td>api</td><td>core</td></tr></tbody></table>"
    assert html_to_markdown(html) == "| Name | Team |\n| --- | --- |\n| api | core |"


def test_a_cell_with_a_pipe_or_a_line_break_cannot_end_its_row_early() -> None:
    html = "<table><tr><th>a</th><th>b</th></tr><tr><td>x | y</td><td><p>one</p><p>two</p></td></tr></table>"
    lines = html_to_markdown(html).splitlines()
    assert lines[2] == "| x \\| y | one two |"
    assert all(line.count("|") - line.count("\\|") == 3 for line in lines)


def test_ragged_rows_are_padded_to_the_widest_row() -> None:
    out = html_to_markdown("<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table>")
    assert out.splitlines()[2] == "| c |  |"


def test_a_nested_table_does_not_leak_its_rows_into_the_outer_table() -> None:
    inner = "<table><tr><td>inner</td></tr></table>"
    out = html_to_markdown(f"<table><tr><td>outer</td><td>{inner}</td></tr></table>")
    assert out == "| outer | inner |\n| --- | --- |"


def test_relative_links_become_absolute_and_anchors_are_dropped() -> None:
    html = '<p><a href="/wiki/spaces/ENG/pages/9/Other">other</a> <a href="#top">top</a> <a href="https://e.com/p">ext</a></p>'
    assert html_to_markdown(html, base_url=_BASE) == (
        "[other](https://x.atlassian.net/wiki/spaces/ENG/pages/9/Other) top [ext](https://e.com/p)"
    )


def test_a_code_block_keeps_its_text_and_language() -> None:
    html = '<pre class="syntaxhighlighter-pre" data-syntaxhighlighter-params="brush: python; gutter: false">a = 1\nb = 2</pre>'
    assert html_to_markdown(html) == "```python\na = 1\nb = 2\n```"


def test_images_and_dates_are_kept_as_text() -> None:
    out = html_to_markdown('<p><img alt="diagram.png" src="/x"/> due <time datetime="2026-11-08"/></p>')
    assert out == "[image: diagram.png] due 2026-11-08"


def test_blockquote_and_rule() -> None:
    assert html_to_markdown("<blockquote><p>quoted</p></blockquote><hr/>") == "> quoted\n\n---"


def test_scripts_styles_and_comments_are_not_content() -> None:
    out = html_to_markdown("<style>p{}</style><p>kept<script>alert(1)</script><!-- note --></p>")
    assert out == "kept"


def test_markup_spread_over_many_divs_still_reads_in_order() -> None:
    assert html_to_markdown("<div><div><p>a</p></div><section><p>b</p></section></div>") == "a\n\nb"


def test_an_empty_body_is_an_empty_string() -> None:
    assert html_to_markdown("<div> </div>") == ""


def test_a_pipe_in_a_link_target_is_encoded_so_a_table_cell_keeps_its_shape() -> None:
    html = '<table><tr><th>q</th></tr><tr><td><a href="https://e.com/?a=b|c">link</a> | text</td></tr></table>'
    row = html_to_markdown(html).splitlines()[2]
    assert row == "| [link](https://e.com/?a=b%7Cc) \\| text |"


def test_code_containing_a_triple_backtick_gets_a_longer_fence() -> None:
    out = html_to_markdown("<pre>```\nnot a fence\n```</pre><p>after</p>")
    assert out == "````\n```\nnot a fence\n```\n````\n\nafter"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<ul><li><ul></ul></li></ul>", ""),
        ("<ul><li><table></table></li><li>kept</li></ul>", "- kept"),
        ("<ol><li><ol></ol></li></ol><p>after</p>", "after"),
        ("<table></table><p>after</p>", "after"),
    ],
)
def test_a_list_or_table_with_nothing_in_it_is_skipped_not_a_crash(html: str, expected: str) -> None:
    """A list item holding only an empty list used to raise IndexError and make the whole page unreadable."""
    assert html_to_markdown(html) == expected
