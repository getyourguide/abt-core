"""Fetch remote skill directories at compile time (reuses existing GitHub client)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from urllib.error import HTTPError

from tenacity import RetryCallState, before_sleep_log, retry, retry_if_exception, stop_after_attempt, wait_exponential

from abt.log import get_logger
from abt.skills.refs import RemoteSkillRef, skill_directory_path, slug_from_ref

__all__ = ["fetch_remote_skill_directory", "materialize_remote_skill"]

logger = get_logger(__name__)

# ValueError and NotADirectoryError are permanent (bad ref args / not-a-directory sentinel).
# 401/404 are permanent (bad credentials / not found) — the GitHub client chains the original
# HTTPError via `raise ... from exc`, so we recover the status code from __cause__ rather than
# string-matching the RuntimeError message. Everything else (429, 5xx, network errors) is
# presumed transient and retried.
#
# 403 is ambiguous on GitHub's REST API: it covers genuine permission denial *and* both primary
# rate limiting (quota exhausted) and secondary rate limiting (abuse detection on rapid/concurrent
# requests — exactly what many parallel compiles hitting the same repo/path can trigger). GitHub
# distinguishes these via response headers, not the status code, so a bare 403 is retried only
# when those headers identify it as rate limiting.
_SKILL_FETCH_NO_RETRY_TYPES: tuple[type[BaseException], ...] = (ValueError, NotADirectoryError)
_PERMANENT_HTTP_CODES = frozenset({401, 404})
_AMBIGUOUS_HTTP_CODES = frozenset({403})


def _is_github_rate_limit_403(exc: HTTPError) -> bool:
    """True if a 403 is GitHub primary/secondary rate limiting rather than a real denial.

    Primary (quota) limiting sets ``X-RateLimit-Remaining: 0``; secondary (abuse detection)
    sets ``Retry-After``. See https://docs.github.com/rest/overview/rate-limits-for-the-rest-api.
    """
    headers = getattr(exc, "headers", None)
    if headers is None:
        return False
    if headers.get("X-RateLimit-Remaining") == "0":
        return True
    return headers.get("Retry-After") is not None


_RATE_LIMIT_WAIT_CEILING_SECONDS = 60.0


def _rate_limit_header_wait_seconds(exc: HTTPError) -> float | None:
    """Seconds to wait per ``Retry-After``/``X-RateLimit-Reset``, capped to a sane ceiling.

    GitHub's rate-limit reset can be minutes away; honoring it outright would stall compiles,
    so the wait is capped rather than removed. Returns ``None`` if neither header is present or
    parseable, letting the caller fall back to plain exponential backoff.
    """
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        try:
            return min(float(retry_after), _RATE_LIMIT_WAIT_CEILING_SECONDS)
        except ValueError:
            pass
    reset_at = headers.get("X-RateLimit-Reset")
    if reset_at is not None:
        try:
            return min(max(float(reset_at) - time.time(), 0.0), _RATE_LIMIT_WAIT_CEILING_SECONDS)
        except ValueError:
            pass
    return None


def _skill_fetch_wait(retry_state: RetryCallState) -> float:
    """Wait per GitHub's advertised rate-limit reset when present, else exponential backoff."""
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    cause = exc.__cause__ if exc is not None else None
    if isinstance(cause, HTTPError):
        header_wait = _rate_limit_header_wait_seconds(cause)
        if header_wait is not None:
            return header_wait
    return wait_exponential(multiplier=1, min=1, max=5)(retry_state)


def _is_retryable_skill_fetch_error(exc: BaseException) -> bool:
    if isinstance(exc, _SKILL_FETCH_NO_RETRY_TYPES):
        return False
    cause = exc.__cause__
    if not isinstance(cause, HTTPError):
        return True
    if cause.code in _PERMANENT_HTTP_CODES:
        return False
    if cause.code in _AMBIGUOUS_HTTP_CODES:
        return _is_github_rate_limit_403(cause)
    return True


_MOCK_SKILL_BODY = (
    "---\nname: mock-remote-skill\ndescription: stub (ABT_MOCK_EXTERNAL_CONTEXT=1)\n---\n"
    "[MOCK] Remote skill unavailable in this environment.\n"
)


def fetch_remote_skill_directory(ref: RemoteSkillRef) -> dict[str, str]:
    """Fetch all files in a remote skill directory.

    Returns a dict mapping relative paths to UTF-8 content.
    If the ref path points to a single file (SKILL.md), wraps it as a dict.
    """
    from abt.infra.config.settings import get_settings

    if get_settings().mock_external_context:
        logger.warning(
            "ABT_MOCK_EXTERNAL_CONTEXT is set: returning stub for remote skill %s %s/%s",
            ref.provider,
            ref.repo,
            ref.path,
        )
        return {"SKILL.md": _MOCK_SKILL_BODY}

    if ref.provider != "github":
        raise ValueError(f"Unsupported remote skill provider: {ref.provider!r}")

    import importlib

    _client = importlib.import_module("abt.adapters.github.client")

    if not _client.github_credentials_configured():
        raise RuntimeError(
            "GitHub credentials are not configured "
            "(set credentials.github.token in profiles.yaml or GITHUB_TOKEN env var)"
        )

    dir_path = skill_directory_path(ref)
    max_attempts = get_settings().skill_fetch_max_attempts
    retry_cfg = dict(
        stop=stop_after_attempt(max_attempts),
        wait=_skill_fetch_wait,
        before_sleep=before_sleep_log(logger, logging.WARNING),
        retry=retry_if_exception(_is_retryable_skill_fetch_error),
        reraise=True,
    )
    fetch_file = retry(**retry_cfg)(lambda: _client.fetch_github_file(repo=ref.repo, path=ref.path, ref=ref.ref))

    try:
        if not dir_path:
            files = {"SKILL.md": fetch_file()}
        else:
            try:
                files = retry(**retry_cfg)(
                    lambda: _client.fetch_github_directory(repo=ref.repo, path=dir_path, ref=ref.ref)
                )()
            except NotADirectoryError:
                files = {"SKILL.md": fetch_file()}
    except Exception as exc:
        exc.add_note(
            f"While fetching remote skill {ref.provider}:{ref.repo}/{ref.path} (up to {max_attempts} attempts)."
        )
        raise

    if not files:
        raise RuntimeError(f"Remote skill directory is empty: {ref.provider}:{ref.repo}/{dir_path}")

    if "SKILL.md" not in files:
        raise RuntimeError(f"Remote skill directory has no SKILL.md: {ref.provider}:{ref.repo}/{dir_path}")

    logger.info(
        "Fetched remote skill directory provider=%s repo=%s path=%s ref=%s (%d files)",
        ref.provider,
        ref.repo,
        dir_path,
        ref.ref or "HEAD",
        len(files),
    )
    return files


def materialize_remote_skill(
    ref: RemoteSkillRef,
    files: dict[str, str],
    *,
    target_dir: Path,
) -> Path:
    """Write fetched skill files to ``target/skills/<provider>/<slug>/``.

    Returns the path to the materialized SKILL.md.
    """
    slug = slug_from_ref(ref)
    skill_dir = target_dir / ref.provider / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        file_path = (skill_dir / rel_path).resolve()
        if not file_path.is_relative_to(skill_dir.resolve()):
            logger.warning("Skipping unsafe path in remote skill: %s", rel_path)
            continue
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
    logger.debug("Materialized remote skill (%d files) to %s", len(files), skill_dir)
    return skill_dir / "SKILL.md"
