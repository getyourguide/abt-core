"""Bundled static assets for the generated docs HTML catalog (single-file output).

Files live alongside this package (``document.html``, ``styles.css``, ``dist/app.js``).
:func:`load_bundled_docs_template` inlines CSS and JS into the HTML shell so
``index.html`` stays self-contained (works from ``file://``).
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import re
from functools import cache
from pathlib import Path

_DOCS_SITE_DIR = Path(__file__).resolve().parent

# Everything the page needs ships inside the HTML (script, styles, fonts and logo as data: URIs); the
# only network use is the same-origin /api of `abt docs serve`. script-src and style-src keep
# 'unsafe-inline' because the page registers inline `onclick=`-style handlers and sets inline styles.
_CSP_DIRECTIVES = (
    "default-src 'none'",
    "script-src 'unsafe-inline'",
    "style-src 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src data:",
    "connect-src 'self'",
    "base-uri 'none'",
    "form-action 'none'",
)

# A <meta> policy travels with a shared index.html but browsers ignore `frame-ancestors` there, so the
# server sends it in the header form.
DOCS_CSP_META = "; ".join(_CSP_DIRECTIVES)
DOCS_CSP_HEADER = f"{DOCS_CSP_META}; frame-ancestors 'none'"


def _load_site_javascript() -> str:
    """Read the Vite bundle built from ``js/*.js`` into ``dist/app.js``, safe to inline in a ``<script>``.

    The bundle carries third-party libraries, and an inline script ends at ``</script`` and can be
    left unterminated by ``<!--`` followed by ``<script``. Both sequences are rewritten to escapes that
    mean the same thing in a JS string, template or regex literal.
    """
    dist_js = _DOCS_SITE_DIR / "dist" / "app.js"
    if not dist_js.is_file():
        raise FileNotFoundError(
            "No docs UI JavaScript found. Run `npm ci && npm run build` in src/abt/site.",
        )
    return dist_js.read_text(encoding="utf-8").replace("<!--", "<\\x21--").replace("</script", "<\\/script")


@cache
def _template_and_build_id() -> tuple[str, str]:
    document = (_DOCS_SITE_DIR / "document.html").read_text(encoding="utf-8")
    css = (_DOCS_SITE_DIR / "styles.css").read_text(encoding="utf-8")
    js = _load_site_javascript()
    template = document.replace("__CSP__", DOCS_CSP_META).replace("__INLINE_CSS__", css).replace("__INLINE_JS__", js)
    try:
        abt_version = importlib.metadata.version("abt-core")
    except importlib.metadata.PackageNotFoundError:
        abt_version = "0.0.0"
    # Hashed before the id is written in, so the id is a pure function of the UI that ships. The version is
    # part of it because a release can change what the page shows without touching these files.
    build_id = hashlib.sha256(f"{abt_version}\n{template}".encode()).hexdigest()[:10]
    return template.replace("__BUILD_ID__", build_id), build_id


def load_bundled_docs_template() -> str:
    """Load the default docs page template with inlined CSS and JavaScript."""
    return _template_and_build_id()[0]


def docs_build_id() -> str:
    """Digest of the UI (shell, styles, bundle) this abt install ships; stamped into every generated page."""
    return _template_and_build_id()[1]


_BUILD_META = re.compile(r'<meta name="abt-docs-build" content="([0-9a-f]+)"')


def read_docs_build_id(index_html: Path) -> str | None:
    """The build id stamped into a generated ``index.html``, or ``None`` if it predates the stamp."""
    # The meta tag sits in <head> right after the CSP; scanning only the start avoids reading a multi-MB page.
    # A test pins the stamp inside this window.
    with index_html.open(encoding="utf-8", errors="replace") as fh:
        match = _BUILD_META.search(fh.read(4096))
    return match.group(1) if match else None


__all__ = [
    "DOCS_CSP_HEADER",
    "DOCS_CSP_META",
    "docs_build_id",
    "load_bundled_docs_template",
    "read_docs_build_id",
]
