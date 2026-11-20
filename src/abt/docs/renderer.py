"""Rendering helpers for docs generation."""

from __future__ import annotations

from pathlib import Path

import orjson


def render_html(template: str, data: dict) -> str:
    """Render docs HTML by replacing the ``__DATA_JSON__`` placeholder."""
    json_blob = orjson.dumps(data, option=orjson.OPT_INDENT_2).decode()
    # The blob is embedded in an inline <script>; orjson leaves "<" raw, so a "</script>" inside any
    # project string (agent prompt, tool source) would end the element. "<", ">" and "&" only occur
    # inside JSON strings, where the \u escapes decode back to the same characters.
    json_blob = json_blob.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return template.replace("__DATA_JSON__", json_blob)


def write_html(output_path: Path, html: str) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html, encoding="utf-8")
    return output_path
