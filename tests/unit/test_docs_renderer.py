"""`render_html` embeds project data in an inline <script>; strings from project files must not break out of it."""

from __future__ import annotations

import json
from html.parser import HTMLParser

from abt.docs.renderer import render_html
from abt.site import load_bundled_docs_template

_DATA_PREFIX = "window.__ABT_DOCS_DATA__="
_PAYLOAD = 'x </script><script>window.__pwned=1</script> <!-- a & b > c "q" \\ end'


class _ScriptCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self._current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self._current = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._current is not None:
            self.scripts.append("".join(self._current))
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(data)


def _render(data: dict) -> list[str]:
    parser = _ScriptCollector()
    parser.feed(render_html(load_bundled_docs_template(), data))
    return parser.scripts


def test_script_closing_tag_in_data_cannot_end_the_data_script() -> None:
    scripts = _render({"agents": [{"prompt": _PAYLOAD}]})

    data_scripts = [s for s in scripts if s.lstrip().startswith(_DATA_PREFIX)]
    assert len(data_scripts) == 1
    assert not any("__pwned" in s for s in scripts if not s.lstrip().startswith(_DATA_PREFIX))


def test_escaped_data_round_trips_to_the_original_strings() -> None:
    data = {"agents": [{"prompt": _PAYLOAD}], "n": 1}

    [data_script] = [s for s in _render(data) if s.lstrip().startswith(_DATA_PREFIX)]

    assert json.loads(data_script.strip().removeprefix(_DATA_PREFIX).removesuffix(";")) == data
