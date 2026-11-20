"""Shared YAML frontmatter parsing for markdown (SKILL.md, docs generator).

Uses the same delimiter rules everywhere: leading ``---``, closing ``\\n---``,
then body. Invalid YAML inside a closed block is treated as no parse (skills
keep the file unchanged; docs treat metadata as empty but still strip the block
for display).

YAML between delimiters is parsed with :class:`frontmatter.default_handlers.YAMLHandler`
(safe loader via ``python-frontmatter``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml
from frontmatter.default_handlers import YAMLHandler

_yaml_handler = YAMLHandler()


@dataclass(frozen=True, slots=True)
class YamlFrontmatterSplit:
    """Result of :func:`split_yaml_frontmatter`."""

    has_closing_delimiter: bool
    """True if a closing ``\\n---`` was found after the opening ``---``."""

    yaml_ok: bool
    """True if YAML between delimiters parsed to a mapping."""

    data: dict[str, object]
    """Parsed frontmatter when ``yaml_ok``; otherwise ``{}``."""

    remainder: str
    """Text after the closing ``---`` line (not stripped)."""

    error: str | None = None
    """Parser error message (with line/column) when ``yaml_ok`` is False due to a parse error."""


def split_yaml_frontmatter(text: str) -> YamlFrontmatterSplit:
    """Split leading YAML frontmatter from *text*.

    If *text* does not start with ``---``, or there is no closing delimiter,
    returns ``has_closing_delimiter=False`` and ``remainder`` is the original
    *text* (caller should not rely on ``remainder`` in that case).
    """
    # Windows editors prefix a BOM; read as plain UTF-8 it would hide the opening ``---`` from every consumer.
    text = text.removeprefix("\ufeff")
    if not text.startswith("---"):
        return YamlFrontmatterSplit(False, False, {}, text)
    end = text.find("\n---", 3)
    if end == -1:
        return YamlFrontmatterSplit(False, False, {}, text)
    # Keep the leading newline after the opening ``---`` so line numbers in any
    # parser error line up with the original file (PyYAML counts from this substring).
    fm_raw = text[3:end]
    remainder = text[end + 4 :]
    try:
        raw = _yaml_handler.load(fm_raw)
    except yaml.YAMLError as exc:
        return YamlFrontmatterSplit(True, False, {}, remainder, error=str(exc))
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return YamlFrontmatterSplit(True, False, {}, remainder, error="frontmatter must be a YAML mapping")
    return YamlFrontmatterSplit(True, True, raw, remainder)


def parse_yaml_frontmatter_dict(text: str) -> dict[str, object]:
    """Return parsed frontmatter mapping, or ``{}`` if absent or unparseable."""
    s = split_yaml_frontmatter(text)
    return s.data if s.yaml_ok else {}


def strip_yaml_frontmatter(text: str) -> str:
    """Return *text* without leading YAML frontmatter; body is stripped."""
    s = split_yaml_frontmatter(text)
    if not s.has_closing_delimiter:
        return text.strip()
    return s.remainder.strip()


# One scan, leftmost match wins: a fenced block or inline code span that starts before a comment keeps its
# text, and a comment that starts before a fence (a commented-out code block) removes the fence with it.
_COMMENT_SCAN = re.compile(
    r"^[ ]{0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^[ ]{0,3}(?P=fence)[`~]*[ \t]*$|\Z)"
    r"|(?P<tick>`+)(?:(?!\n[ \t]*\n).)+?(?P=tick)"
    r"|(?P<lead>^[ \t]*)?(?P<comment><!--.*?-->)(?:(?P<eol>[ \t]*\n(?P<gap>[ \t]*\n)?)|(?P<trail>[ \t]+(?=\S)))?",
    re.DOTALL | re.MULTILINE,
)


def strip_html_comments(text: str) -> str:
    """Remove ``<!-- ... -->`` comments from a Markdown body, keeping fenced code blocks and inline code intact.

    A comment alone on its line takes the line with it (and one surrounding blank line, so paragraphs do not
    gain a double gap); an inline comment leaves a single space between its neighbours. An unterminated
    ``<!--`` is left as written.
    """

    def _drop(m: re.Match[str]) -> str:
        if m.group("comment") is None:
            return m.group(0)
        eol = m.group("eol") or ""
        if m.group("lead") is not None and eol:
            start = m.start()
            after_blank = start == 0 or text[start - 2 : start] == "\n\n"
            return "" if after_blank else (m.group("gap") or "")
        start = m.start("comment")
        space_before = start == 0 or text[start - 1] in " \t\n"
        if space_before:
            return (m.group("lead") or "") + eol
        # A following comment adds the space itself, so adjacent comments do not stack two.
        glued = not eol and text[m.end() : m.end() + 1].strip() != "" and not text.startswith("<!--", m.end())
        return (m.group("lead") or "") + eol + (m.group("trail") or (" " if glued else ""))

    return _COMMENT_SCAN.sub(_drop, text)
