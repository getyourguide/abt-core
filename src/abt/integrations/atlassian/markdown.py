"""Confluence rendered HTML (``body.view``) to Markdown.

Flattening a page with a tag stripper loses what an agent needs to read it: headings, list nesting,
table rows and link targets. The rendered ``view`` body is plain HTML (macros are already expanded
server-side), so a small tree walk over it is enough. It uses only the standard library so the
conversion works without any optional extra installed.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

_SKIP_TAGS = frozenset({"style", "script", "head"})
_VOID_TAGS = frozenset({"br", "hr", "img", "col", "input", "meta", "link", "wbr", "area", "base", "source", "embed"})
_HEADING = re.compile(r"h([1-6])")
_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "header", "footer", "ul", "ol", "li", "table", "pre", "blockquote", "hr"}
)
_BRUSH = re.compile(r"brush:\s*([A-Za-z0-9+#-]+)")


class _Node:
    """An element: its tag, attributes and children (child elements or text strings)."""

    __slots__ = ("attrs", "children", "name", "parent")

    def __init__(self, name: str, attrs: dict[str, str], parent: _Node | None) -> None:
        self.name = name
        self.attrs = attrs
        self.parent = parent
        self.children: list[_Node | str] = []

    def get(self, key: str, default: str = "") -> str:
        return self.attrs.get(key, default)

    def get_text(self) -> str:
        return "".join(c if isinstance(c, str) else c.get_text() for c in self.children)

    def find_all(self, names: set[str], *, recursive: bool = True) -> list[_Node]:
        found: list[_Node] = []
        for child in self.children:
            if isinstance(child, _Node):
                if child.name in names:
                    found.append(child)
                if recursive:
                    found.extend(child.find_all(names))
        return found

    def find_parent(self, name: str) -> _Node | None:
        node = self.parent
        while node is not None and node.name != name:
            node = node.parent
        return node


class _TreeBuilder(HTMLParser):
    """Builds a tolerant element tree: an unmatched end tag is ignored, a missing one is closed at the end."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("[document]", {}, None)
        self._open = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, {k: v or "" for k, v in attrs}, self._open)
        self._open.children.append(node)
        if tag not in _VOID_TAGS:
            self._open = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open.children.append(_Node(tag, {k: v or "" for k, v in attrs}, self._open))

    def handle_endtag(self, tag: str) -> None:
        node: _Node | None = self._open
        while node is not None and node.name != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self._open = node.parent

    def handle_data(self, data: str) -> None:
        self._open.children.append(data)


def html_to_markdown(html: str, *, base_url: str = "") -> str:
    """Render *html* as Markdown; relative links are resolved against *base_url*."""
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    text = "\n\n".join(_Renderer(base_url).blocks(builder.root))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _tag_name(node: _Node | str) -> str:
    return node.name if isinstance(node, _Node) else ""


class _Renderer:
    def __init__(self, base_url: str) -> None:
        self._base = base_url.rstrip("/") + "/" if base_url else ""

    def blocks(self, node: _Node) -> list[str]:
        """Block-level pieces of *node*'s children; runs of inline content become one paragraph each."""
        out: list[str] = []
        run: list[str] = []

        def flush() -> None:
            text = "".join(run).strip()
            run.clear()
            if text:
                out.append(text)

        for child in node.children:
            name = _tag_name(child)
            if name in _SKIP_TAGS:
                continue
            if isinstance(child, _Node) and (name in _BLOCK_TAGS or _HEADING.fullmatch(name)):
                flush()
                out.extend(self._block(child, name))
            else:
                run.append(self.inline(child))
        flush()
        return out

    def _block(self, node: _Node, name: str) -> list[str]:
        heading = _HEADING.fullmatch(name)
        if heading:
            text = self.inline(node).strip()
            return [f"{'#' * int(heading.group(1))} {text}"] if text else []
        # A list or table with nothing in it renders as "", which must not become a block of its own.
        if name in ("ul", "ol"):
            rendered = self._list(node, ordered=name == "ol")
            return [rendered] if rendered else []
        if name == "table":
            rendered = self._table(node)
            return [rendered] if rendered else []
        if name == "pre":
            return [self._code_block(node)]
        if name == "blockquote":
            quoted = "\n\n".join(self.blocks(node))
            return ["\n".join(f"> {line}" for line in quoted.splitlines())] if quoted else []
        if name == "hr":
            return ["---"]
        return self.blocks(node)

    def _list(self, node: _Node, *, ordered: bool) -> str:
        lines: list[str] = []
        items = [c for c in node.children if isinstance(c, _Node) and c.name == "li"]
        for number, item in enumerate(items, start=1):
            prefix = f"{number}. " if ordered else "- "
            parts = self.blocks(item)
            if not parts:
                continue
            body = "\n".join(parts).splitlines()
            lines.append(prefix + body[0])
            lines.extend(" " * len(prefix) + line for line in body[1:])
        return "\n".join(lines)

    def _table(self, node: _Node) -> str:
        rows = [
            [self._cell(c) for c in tr.find_all({"th", "td"}, recursive=False)]
            for tr in node.find_all({"tr"})
            if tr.find_parent("table") is node
        ]
        rows = [r for r in rows if r]
        if not rows:
            return ""
        width = max(len(r) for r in rows)
        padded = [r + [""] * (width - len(r)) for r in rows]
        lines = ["| " + " | ".join(row) + " |" for row in padded]
        lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
        return "\n".join(lines)

    def _cell(self, cell: _Node) -> str:
        # A pipe or newline inside a cell would end the Markdown row early.
        return re.sub(r"\s+", " ", self.inline(cell)).strip().replace("|", "\\|")

    def _code_block(self, node: _Node) -> str:
        brush = _BRUSH.search(node.get("data-syntaxhighlighter-params"))
        code = node.get_text().strip("\n")
        # A fence longer than any backtick run in the code cannot be closed by the code itself.
        longest = max((len(run) for run in re.findall(r"`+", code)), default=0)
        fence = "`" * max(3, longest + 1)
        return f"{fence}{brush.group(1) if brush else ''}\n{code}\n{fence}"

    def inline(self, node: _Node | str) -> str:
        if isinstance(node, str):
            return re.sub(r"\s+", " ", node)
        name = node.name
        if name in _SKIP_TAGS:
            return ""
        if name == "br":
            return "\n"
        inner = "".join(self.inline(c) for c in node.children)
        handler: Any = {"a": self._link, "img": self._image, "time": self._time}.get(name)
        if handler:
            return handler(node, inner)
        if name in ("strong", "b") and inner.strip():
            return f"**{inner.strip()}**"
        if name in ("em", "i") and inner.strip():
            return f"*{inner.strip()}*"
        if name == "code" and inner.strip():
            return f"`{inner.strip()}`"
        return f" {inner} " if name in _BLOCK_TAGS else inner

    def _link(self, node: _Node, inner: str) -> str:
        label = inner.strip()
        href = node.get("href").strip()
        if not href or href.startswith("#") or not label:
            return inner
        # A pipe in the target would be read as a table cell separator once the link sits in a cell.
        target = (urljoin(self._base, href) if self._base else href).replace("|", "%7C")
        return f"[{label}]({target})"

    @staticmethod
    def _image(node: _Node, _inner: str) -> str:
        name = node.get("alt") or node.get("data-linked-resource-default-alias") or "image"
        return f"[image: {name}]"

    @staticmethod
    def _time(node: _Node, inner: str) -> str:
        return node.get("datetime") or inner
