"""Tests for shared markdown YAML frontmatter parsing."""

from __future__ import annotations

from pathlib import Path

from abt.infra.yaml.frontmatter import (
    parse_yaml_frontmatter_dict,
    split_yaml_frontmatter,
    strip_yaml_frontmatter,
)


def test_split_no_frontmatter():
    s = split_yaml_frontmatter("# Hello\n")
    assert not s.has_closing_delimiter
    assert not s.yaml_ok
    assert s.data == {}


def test_a_leading_bom_does_not_hide_the_frontmatter():
    s = split_yaml_frontmatter("\ufeff---\ndescription: d\n---\nBody\n")
    assert s.has_closing_delimiter and s.yaml_ok
    assert s.data == {"description": "d"}
    assert s.remainder == "\nBody\n"


def test_split_valid_frontmatter():
    text = "---\nfoo: 1\nbar: two\n---\n\nBody line\n"
    s = split_yaml_frontmatter(text)
    assert s.has_closing_delimiter
    assert s.yaml_ok
    assert s.data == {"foo": 1, "bar": "two"}
    assert s.remainder == "\n\nBody line\n"


def test_split_open_without_close():
    s = split_yaml_frontmatter("---\nfoo: 1\n")
    assert not s.has_closing_delimiter


def test_parse_dict_empty_when_invalid_yaml_in_block():
    text = "---\nfoo: [unclosed\n---\nbody\n"
    assert parse_yaml_frontmatter_dict(text) == {}


def test_strip_removes_block_even_when_yaml_invalid():
    text = "---\nfoo: [bad\n---\nrest\n"
    assert strip_yaml_frontmatter(text) == "rest"


def test_strip_no_block_returns_stripped_full_text():
    assert strip_yaml_frontmatter("  plain  ") == "plain"


class TestStripHtmlComments:
    def test_removes_inline_and_whole_line_comments(self) -> None:
        from abt.infra.yaml.frontmatter import strip_html_comments

        text = "Intro <!-- note --> text.\n\n<!-- own line -->\n\nNext.\n"
        assert strip_html_comments(text) == "Intro text.\n\nNext.\n"

    def test_comment_between_words_without_spaces_keeps_one_space(self) -> None:
        from abt.infra.yaml.frontmatter import strip_html_comments

        assert strip_html_comments("Intro<!-- note -->text") == "Intro text"
        assert strip_html_comments("a<!-- x --><!-- y -->b") == "a b"
        assert strip_html_comments("a<!-- x -->\nb") == "a\nb"

    def test_removes_multiline_comment(self) -> None:
        from abt.infra.yaml.frontmatter import strip_html_comments

        assert strip_html_comments("a\n<!--\nline1\nline2\n-->\nb\n") == "a\nb\n"

    def test_keeps_fenced_code_and_inline_code(self) -> None:
        from abt.infra.yaml.frontmatter import strip_html_comments

        text = "```html\n<!-- keep -->\n```\n\n~~~\n<!-- keep too -->\n~~~\n\nUse `<!-- x -->` here.\n"
        assert strip_html_comments(text) == text

    def test_comment_wrapping_a_fence_is_removed_with_it(self) -> None:
        from abt.infra.yaml.frontmatter import strip_html_comments

        text = "a\n<!--\n```py\nx = 1\n```\n-->\nb\n"
        assert strip_html_comments(text) == "a\nb\n"

    def test_unterminated_comment_is_left_alone(self) -> None:
        from abt.infra.yaml.frontmatter import strip_html_comments

        assert strip_html_comments("a <!-- never closed") == "a <!-- never closed"


def test_agent_and_prompt_bodies_are_stripped_at_discovery(tmp_path: Path) -> None:
    from abt.artifacts.discovery import AgentDiscovery
    from abt.artifacts.prompts import discover_prompt_markdown_files

    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "a.md").write_text("---\ndescription: d\n---\n\nDo it.\n<!-- internal note -->\nDone.\n")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "p.md").write_text("Hello <!-- note -->world\n")

    node = AgentDiscovery(agents_dir=agents, base_dir=tmp_path).discover()["a"]
    assert node.system_prompt == "Do it.\nDone."
    assert node.raw_system_prompt == "Do it.\nDone."
    found = discover_prompt_markdown_files(prompts, project_name="proj", project_root=tmp_path)
    assert found["p"].content == "Hello world\n"
