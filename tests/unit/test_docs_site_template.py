"""Structural regression tests for the bundled docs UI HTML shell (`abt.site.document.html`).

Each tab pane must close its own `<div>`. A dangling open `<div>` silently nests every later pane
(Catalog, Resources, Integrations, Lifecycle) *inside* the Lineage pane: browsers auto-close it at
`</main>`, so the page still parses, but the nested panes inherit `display: none` and render as blank
tabs. The same nesting must not move `#detail-panel` inside `.lineage-center-wrap`.

These tests walk the raw template with the stdlib `html.parser` (no JS execution, no extra
test dependency) so they catch DOM-nesting regressions independent of any browser or headless
DOM tooling.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path

import pytest

from abt.site import (
    DOCS_CSP_HEADER,
    DOCS_CSP_META,
    docs_build_id,
    load_bundled_docs_template,
    read_docs_build_id,
)

_VOID_ELEMENTS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)

_TOP_LEVEL_TAB_PANE_IDS = {
    "overview-pane",
    "agents-pane",
    "catalog-pane",
    "resources-pane",
    "integrations-pane",
    "lifecycle-pane",
}


class _Node:
    __slots__ = ("classes", "id", "parent", "tag")

    def __init__(self, tag: str, node_id: str | None, classes: frozenset[str], parent: _Node | None) -> None:
        self.tag = tag
        self.id = node_id
        self.classes = classes
        self.parent = parent


class _DomTreeParser(HTMLParser):
    """Builds just enough of a DOM tree (parent links keyed by id/class) to assert nesting."""

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[_Node] = []
        self.by_id: dict[str, _Node] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        node_id = attr_map.get("id")
        classes = frozenset((attr_map.get("class") or "").split())
        parent = self._stack[-1] if self._stack else None
        node = _Node(tag, node_id, classes, parent)
        if node_id:
            self.by_id[node_id] = node
        if tag not in _VOID_ELEMENTS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        node_id = attr_map.get("id")
        if node_id:
            classes = frozenset((attr_map.get("class") or "").split())
            parent = self._stack[-1] if self._stack else None
            self.by_id[node_id] = _Node(tag, node_id, classes, parent)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return


def _parse_template() -> _DomTreeParser:
    parser = _DomTreeParser()
    parser.feed(load_bundled_docs_template())
    return parser


def test_top_level_tab_panes_are_siblings_under_main_content() -> None:
    """Every `.tab-pane` must be a direct child of `#main-content`, never nested in another pane.

    If one pane is missing a closing tag, later panes get swallowed as descendants of the
    unclosed one and inherit its `display: none` — they become permanently invisible even
    though their own `.active` class is toggled correctly.
    """
    dom = _parse_template()
    main_content = dom.by_id.get("main-content")
    assert main_content is not None, "#main-content not found in template"

    for pane_id in _TOP_LEVEL_TAB_PANE_IDS:
        pane = dom.by_id.get(pane_id)
        assert pane is not None, f"#{pane_id} not found in template"
        assert pane.parent is main_content, (
            f"#{pane_id} must be a direct child of #main-content, not nested inside another tab pane "
            f"(missing a closing </div> somewhere upstream)"
        )


def test_detail_panel_is_sibling_of_lineage_center_wrap() -> None:
    """`#detail-panel` must sit beside `.lineage-center-wrap` (flex row), not inside it.

    Nesting it inside the center column collapses the flex layout so the panel renders on
    top of the graph/legend instead of as a right-hand sidebar.
    """
    dom = _parse_template()
    detail_panel = dom.by_id.get("detail-panel")
    assert detail_panel is not None, "#detail-panel not found in template"
    center_wrap = detail_panel.parent
    assert center_wrap is not None
    assert "lineage-main-row" in center_wrap.classes, (
        "#detail-panel's parent must be .lineage-main-row (a flex-row sibling of "
        ".lineage-center-wrap), not nested inside the center column"
    )


class _ExternalResourceCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.external: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name in ("src", "href"):
            value = dict(attrs).get(name) or ""
            if tag in {"script", "link", "img", "iframe"} and value.startswith(("http://", "https://", "//")):
                self.external.append(f"<{tag} {name}={value}>")


def test_template_loads_nothing_from_the_network() -> None:
    """The page is one self-contained file: libraries and fonts are bundled, so it works offline from file://."""
    collector = _ExternalResourceCollector()
    collector.feed(load_bundled_docs_template())
    assert collector.external == []


def test_inlined_bundle_cannot_end_or_unbalance_its_script_element() -> None:
    """Bundled libraries may contain `</script` or `<!--`, which end or derail an inline <script>."""
    template = load_bundled_docs_template()
    js = template[template.index("<script>\n") + len("<script>\n") :]
    js = js[: js.rindex("</script>")]
    assert "</script" not in js
    assert "<!--" not in js


def test_template_embeds_a_policy_that_travels_with_a_shared_file() -> None:
    """A shared index.html is opened from file://, so the policy has to be in the page itself.

    Browsers ignore `frame-ancestors` in a <meta>; the server header carries it.
    """
    template = load_bundled_docs_template()
    assert f'<meta http-equiv="Content-Security-Policy" content="{DOCS_CSP_META}">' in template
    assert "__CSP__" not in template
    assert "frame-ancestors" not in DOCS_CSP_META
    assert f"{DOCS_CSP_META}; frame-ancestors 'none'" == DOCS_CSP_HEADER


def test_policy_allows_no_remote_origin_and_no_eval() -> None:
    """Everything is bundled (see the test above), so no directive may name a remote origin."""
    directives = dict(d.split(" ", 1) for d in DOCS_CSP_HEADER.split("; "))
    assert directives["default-src"] == "'none'"
    assert directives["connect-src"] == "'self'"
    assert directives["frame-ancestors"] == "'none'"
    for name, sources in directives.items():
        assert "http" not in sources and "*" not in sources, name
        assert "unsafe-eval" not in sources, name


def test_template_is_stamped_with_its_build_id(tmp_path: Path) -> None:
    """`abt docs serve` compares this stamp with the installed UI to spot a page generated by an older build."""
    template = load_bundled_docs_template()
    assert "__BUILD_ID__" not in template
    index = tmp_path / "index.html"
    index.write_text(template, encoding="utf-8")
    assert read_docs_build_id(index) == docs_build_id()


def test_page_without_a_stamp_has_no_build_id(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text("<html><head><title>old</title></head></html>", encoding="utf-8")
    assert read_docs_build_id(index) is None


def test_build_id_changes_with_the_installed_abt_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """A release can change the generated page without touching the UI files, so the version is part of the id."""
    from abt import site

    before = docs_build_id()
    monkeypatch.setattr(site.importlib.metadata, "version", lambda _name: "999.0.0")
    site._template_and_build_id.cache_clear()
    try:
        assert docs_build_id() != before
    finally:
        monkeypatch.undo()
        site._template_and_build_id.cache_clear()
    assert docs_build_id() == before


def test_build_stamp_sits_within_the_window_read_from_the_page_start() -> None:
    """`read_docs_build_id` scans only the page start; moving the meta tag past it would mark every page unstamped."""
    template = load_bundled_docs_template()
    assert template.index('name="abt-docs-build"') < 4096
