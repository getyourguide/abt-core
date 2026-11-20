"""Fetch a single GitHub repository file as plain text (compile-time context)."""

from __future__ import annotations

from abt.adapters.github.client import fetch_github_file, github_credentials_configured
from abt.log import get_logger

logger = get_logger(__name__)


def fetch_file(
    *,
    repo: str,
    path: str,
    ref: str | None = None,
    token: str | None = None,
) -> str:
    override = str(token or "").strip() or None
    if not github_credentials_configured(token_override=override):
        raise RuntimeError(
            "GitHub credentials are not configured "
            "(set credentials.github.token in profiles.yaml or GITHUB_TOKEN env var, "
            "or pass token= in the context call)"
        )
    text = fetch_github_file(repo=repo, path=path, ref=ref, token_override=override)
    filename = path.strip().split("/")[-1] or path.strip()
    logger.debug("GitHub context resolved path=%s bytes=%s", path, len(text.encode("utf-8")))
    return f"# {filename}\n\n{text}"
