"""Agent catalog HTML documentation generator.

Expects a pre-compiled :class:`~abt.artifacts.WritableManifest` (from
``compile_manifest``). The catalog shows agent-to-agent execution order as
``workflow_memberships`` (serialized per agent in the embedded JSON): the ``workflows/*.yaml``
workflow(s) an agent belongs to, its 1-based step position, and its direct
predecessors/successors within each workflow — never from ``activates``/``child_map``, which
describe tool delegation, not order.

Reads catalog data via ``build_data_from_manifest()`` (SKILL.md entries, MCP
metadata, Python ``tools/`` discovery, etc.) and writes a self-contained HTML site
(default path under ``target/docs/``).

Usage (typical):
    abt docs generate
    abt docs serve
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

from abt.docs.collector import build_data_from_manifest
from abt.docs.renderer import render_html, write_html
from abt.log import get_logger
from abt.site import load_bundled_docs_template

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# HTML template (split across abt/site/)
# ---------------------------------------------------------------------------

_HTML_TEMPLATE = load_bundled_docs_template()

# Cap inlined logo size so a huge or malicious file cannot blow up the HTML bundle.
_MAX_INLINE_LOGO_BYTES = 512 * 1024
_FALLBACK_BRAND = '<span class="brand-title-fallback">abt docs</span>'


def _brand_logo_html(project_root: Path) -> str:
    """Inline ``docs/images/logo.png`` as a data URI for single-file HTML output.

    Rejects symlinks (avoid following outside the project root), requires the resolved
    path to stay under *project_root*, and enforces a max file size before base64-inlining.
    """
    root = project_root.resolve()
    logo = root / "docs" / "images" / "logo.png"
    if logo.is_symlink():
        return _FALLBACK_BRAND
    try:
        resolved = logo.resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        return _FALLBACK_BRAND
    if not resolved.is_file() or resolved.is_symlink():
        return _FALLBACK_BRAND
    try:
        size = resolved.stat().st_size
    except OSError:
        return _FALLBACK_BRAND
    if size == 0 or size > _MAX_INLINE_LOGO_BYTES:
        return _FALLBACK_BRAND
    try:
        raw = resolved.read_bytes()
    except OSError:
        return _FALLBACK_BRAND
    b64 = base64.standard_b64encode(raw).decode("ascii")
    return f'<img class="brand-logo" src="data:image/png;base64,{b64}" alt="abt docs" />'


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def generate(
    out_path: Path,
    *,
    manifest,
    project_root: Path | None = None,
) -> Path:
    """Render the docs HTML catalog.

    *project_root* selects the project for branding (logo path) and, when set, for
    scanning ``tools/*.py`` for the MCPs & Tools tab. If omitted, ``ABT_PROJECT_ROOT``
    is used when set; otherwise the current working directory is used only for
    assets (logo), not for Python tool discovery (avoids importing arbitrary
    ``tools/`` from an unintended cwd).
    """
    pr_kw = project_root.resolve() if project_root is not None else None
    env_raw = os.environ.get("ABT_PROJECT_ROOT")
    env_pr = Path(env_raw).resolve() if env_raw else None
    asset_root = pr_kw or env_pr or Path.cwd().resolve()
    tools_catalog_root = pr_kw or env_pr
    data = build_data_from_manifest(manifest, project_root=tools_catalog_root)
    template = _HTML_TEMPLATE.replace("__BRAND_LOGO_HTML__", _brand_logo_html(asset_root))
    html = render_html(template, data)
    write_html(out_path, html)
    logger.info("Generated docs at: %s", out_path)
    return out_path
