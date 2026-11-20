"""GitHub REST API helpers for compile-time context (Bearer token)."""

from __future__ import annotations

import base64
import json
import os
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from abt.infra.http_redirect import parse_origin, urlopen_same_origin_headers
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.profiles import ProfileTarget

logger = get_logger(__name__)

_GITHUB_API = "https://api.github.com"
_DEFAULT_TIMEOUT = 60.0
# Hosts GitHub serves ``download_url`` from (raw content and Git LFS media).
_GITHUB_DOWNLOAD_HOSTS = frozenset({"raw.githubusercontent.com", "media.githubusercontent.com"})


def _is_github_download_url(url: str) -> bool:
    """Whether *url* may receive the Bearer token: the API origin or a GitHub content host over https on 443.

    ``download_url`` comes from the API response body, so it must not be able to name an arbitrary host.
    """
    origin = parse_origin(url)
    if origin is None:
        return False
    scheme, host, port = origin
    return origin == parse_origin(_GITHUB_API) or (scheme == "https" and host in _GITHUB_DOWNLOAD_HOSTS and port == 443)


def _github_owner_repo_segments(repo_s: str) -> tuple[str, str]:
    """Split ``owner/name`` and validate for safe insertion into the API path."""
    if repo_s.count("/") != 1:
        raise ValueError(
            "GitHub context requires repo as exactly one owner/name pair "
            "(e.g. octocat/Hello-World), with no extra slashes"
        )
    owner, name = repo_s.split("/", 1)
    owner, name = owner.strip(), name.strip()
    if not owner or not name:
        raise ValueError("GitHub context requires non-empty owner and repository name")
    for label, seg in (("owner", owner), ("name", name)):
        if any(c in seg for c in "?#/\r\n\t "):
            raise ValueError(f"GitHub repo {label} contains invalid characters: {seg!r}")
        if not (
            seg[0].isascii()
            and seg[0].isalnum()
            and seg[-1].isascii()
            and seg[-1].isalnum()
            and all((c.isascii() and c.isalnum()) or c in "._-" for c in seg)
        ):
            raise ValueError(f"GitHub repo {label} must be alphanumeric with optional . _ - (got {seg!r})")
    return owner, name


def _http_error_body_preview(exc: HTTPError, *, limit: int = 240) -> str:
    try:
        raw = exc.read()
        text = raw.decode("utf-8", errors="replace").strip()
        return text[:limit] + ("…" if len(text) > limit else "")
    except Exception:
        return ""


def _github_user_agent() -> str:
    try:
        return f"abt-core/{package_version('abt-core')}"
    except PackageNotFoundError:
        return "abt-core/unknown"


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": _github_user_agent(),
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_token_from_profile(*, profile: ProfileTarget | None = None) -> str:
    """Return ``credentials.github.token`` from *profile* or the active runtime profile.

    Returns empty string when no profile is active (e.g. compile without
    ``activate_project``) so callers can fall back to ``GITHUB_TOKEN``.
    """
    if profile is not None:
        return str(profile.get_credentials("github").get("token", "") or "").strip()
    try:
        from abt.exceptions import ProfileError
        from abt.runtime_context import get_profile

        return str(get_profile().get_credentials("github").get("token", "") or "").strip()
    except ProfileError:
        return ""


def get_github_token(*, token_override: str | None = None, profile: ProfileTarget | None = None) -> str:
    """Resolve Bearer token: inline override, then ``credentials.github.token``, then ``GITHUB_TOKEN``, then ``GH_TOKEN``.

    The one resolver for REST calls and for the git/gh subprocess environment.
    """
    if token_override is not None:
        o = str(token_override).strip()
        if o:
            return o
    cred = _github_token_from_profile(profile=profile)
    if cred:
        return cred
    return next((t for t in (str(os.environ.get(v, "") or "").strip() for v in ("GITHUB_TOKEN", "GH_TOKEN")) if t), "")


def github_credentials_configured(
    *,
    token_override: str | None = None,
    profile: ProfileTarget | None = None,
) -> bool:
    return bool(get_github_token(token_override=token_override, profile=profile))


def fetch_github_file(
    *,
    repo: str,
    path: str,
    ref: str | None = None,
    token_override: str | None = None,
    profile: ProfileTarget | None = None,
    timeout: float | None = None,
) -> str:
    """GET ``/repos/{repo}/contents/{path}``; return decoded file body (UTF-8)."""
    token = get_github_token(token_override=token_override, profile=profile)
    if not token:
        raise RuntimeError(
            "GitHub credentials are not configured "
            "(set credentials.github.token in profiles.yaml or GITHUB_TOKEN env var)"
        )

    repo_s = str(repo or "").strip()
    path_s = str(path or "").strip().lstrip("/")
    if not repo_s:
        raise ValueError("GitHub context requires repo as owner/name")
    if not path_s:
        raise ValueError("GitHub context requires path")

    owner, repo_name = _github_owner_repo_segments(repo_s)
    encoded_owner = quote(owner, safe="")
    encoded_repo = quote(repo_name, safe="")
    encoded_path = quote(path_s, safe="/")
    url = f"{_GITHUB_API}/repos/{encoded_owner}/{encoded_repo}/contents/{encoded_path}"
    ref_s = str(ref or "").strip()
    if ref_s:
        url += f"?ref={quote(ref_s, safe='')}"

    t = float(timeout if timeout is not None else _DEFAULT_TIMEOUT)
    req = Request(url, headers=_github_headers(token), method="GET")
    logger.debug("GitHub context fetch repo=%s/%s path=%s ref=%s", owner, repo_name, path_s, ref_s or "(default)")

    try:
        with urlopen_same_origin_headers(req, timeout=t) as resp:
            raw = resp.read()
    except HTTPError as exc:
        code = exc.code
        if code == 401:
            raise RuntimeError("GitHub API rejected credentials (HTTP 401)") from exc
        if code == 403:
            detail = _http_error_body_preview(exc)
            msg = (
                "GitHub API returned HTTP 403 (forbidden, rate limit, SSO, or private repo policy). "
                "See https://docs.github.com/rest/overview/rate-limits-for-the-rest-api"
            )
            if detail:
                msg += f" - response: {detail}"
            raise RuntimeError(msg) from exc
        if code == 404:
            raise RuntimeError(f"GitHub file not found: {repo_s}/{path_s}") from exc
        raise RuntimeError(f"GitHub API error (HTTP {code})") from exc
    except URLError as exc:
        raise RuntimeError(f"GitHub request failed: {exc}") from exc

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("GitHub API returned invalid JSON") from exc

    if isinstance(payload, list):
        raise RuntimeError(f"GitHub path is a directory, not a file: {path_s!r}")

    if not isinstance(payload, dict):
        raise RuntimeError("GitHub API returned unexpected payload")

    if payload.get("type") != "file":
        raise RuntimeError(f"GitHub path is not a file (type={payload.get('type')!r})")

    encoding = str(payload.get("encoding", "") or "")
    content_b64 = str(payload.get("content", "") or "").replace("\n", "")

    if encoding == "base64" and content_b64:
        try:
            return base64.b64decode(content_b64).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("GitHub file content could not be decoded as UTF-8") from exc

    # Large files (>1 MB): GitHub omits base64 content and provides download_url instead.
    download_url = str(payload.get("download_url") or "").strip()
    if not download_url:
        raise RuntimeError(
            "GitHub file has no base64 content and no download_url (symlink, binary, or unsupported encoding)"
        )

    if not _is_github_download_url(download_url):
        raise RuntimeError("GitHub download_url points outside GitHub; refusing to send credentials to it")

    logger.debug("GitHub large-file fallback via download_url for %s/%s", repo_s, path_s)
    raw_req = Request(
        download_url,
        headers={"Authorization": f"Bearer {token}", "User-Agent": _github_user_agent()},
        method="GET",
    )
    try:
        with urlopen_same_origin_headers(raw_req, timeout=t) as resp:
            raw_content = resp.read()
    except HTTPError as exc:
        raise RuntimeError(f"GitHub download_url fetch failed (HTTP {exc.code})") from exc
    except URLError as exc:
        raise RuntimeError(f"GitHub download_url request failed: {exc}") from exc

    try:
        return raw_content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("GitHub file downloaded via download_url is not valid UTF-8") from exc


def fetch_github_directory(
    *,
    repo: str,
    path: str,
    ref: str | None = None,
    token_override: str | None = None,
    profile: ProfileTarget | None = None,
    timeout: float | None = None,
    max_files: int = 50,
    max_total_bytes: int = 5 * 1024 * 1024,
) -> dict[str, str]:
    """Fetch all files in a GitHub directory tree recursively.

    Returns a dict mapping relative paths (within *path*) to UTF-8 file content.
    Uses ``GET /repos/{owner}/{repo}/contents/{path}`` which returns a JSON array
    for directories.

    When *path* points to a single file instead of a directory, raises
    :class:`NotADirectoryError` so callers can fall back to single-file fetch.

    Safety limits: *max_files* caps the total number of files fetched; *max_total_bytes*
    caps cumulative content size. Binary (non-UTF-8) files are silently skipped.
    """
    token = get_github_token(token_override=token_override, profile=profile)
    if not token:
        raise RuntimeError(
            "GitHub credentials are not configured "
            "(set credentials.github.token in profiles.yaml or GITHUB_TOKEN env var)"
        )

    repo_s = str(repo or "").strip()
    path_s = str(path or "").strip().lstrip("/")
    if not repo_s:
        raise ValueError("GitHub context requires repo as owner/name")

    owner, repo_name = _github_owner_repo_segments(repo_s)
    t = float(timeout if timeout is not None else _DEFAULT_TIMEOUT)

    files: dict[str, str] = {}
    total_bytes = 0

    def _fetch_dir(dir_path: str, rel_prefix: str) -> None:
        nonlocal total_bytes
        if len(files) >= max_files:
            return

        encoded_owner = quote(owner, safe="")
        encoded_repo = quote(repo_name, safe="")
        encoded_path = quote(dir_path.lstrip("/"), safe="/")
        url = f"{_GITHUB_API}/repos/{encoded_owner}/{encoded_repo}/contents/{encoded_path}"
        ref_s = str(ref or "").strip()
        if ref_s:
            url += f"?ref={quote(ref_s, safe='')}"

        req = Request(url, headers=_github_headers(token), method="GET")

        try:
            with urlopen_same_origin_headers(req, timeout=t) as resp:
                raw = resp.read()
        except HTTPError as exc:
            if exc.code == 404:
                raise RuntimeError(f"GitHub directory not found: {repo_s}/{dir_path}") from exc
            raise RuntimeError(f"GitHub API error (HTTP {exc.code}) fetching directory {dir_path}") from exc
        except URLError as exc:
            raise RuntimeError(f"GitHub request failed: {exc}") from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("GitHub API returned invalid JSON") from exc

        if isinstance(payload, dict):
            raise NotADirectoryError(f"GitHub path is a file, not a directory: {dir_path!r}")

        if not isinstance(payload, list):
            raise RuntimeError("GitHub API returned unexpected payload for directory listing")

        for entry in payload:
            if len(files) >= max_files or total_bytes >= max_total_bytes:
                logger.warning(
                    "Remote skill directory fetch hit safety limit (files=%d, bytes=%d) for %s/%s",
                    len(files),
                    total_bytes,
                    repo_s,
                    dir_path,
                )
                return

            entry_type = entry.get("type", "")
            entry_path = entry.get("path", "")
            entry_name = entry.get("name", "")

            if entry_type == "dir":
                _fetch_dir(entry_path, f"{rel_prefix}{entry_name}/")
            elif entry_type == "file":
                content_b64 = str(entry.get("content", "") or "").replace("\n", "")
                encoding = str(entry.get("encoding", "") or "")

                text: str | None = None
                if encoding == "base64" and content_b64:
                    try:
                        text = base64.b64decode(content_b64).decode("utf-8")
                    except (ValueError, UnicodeDecodeError):
                        logger.debug("Skipping binary file: %s", entry_path)
                        continue
                else:
                    download_url = str(entry.get("download_url") or "").strip()
                    if not download_url:
                        continue
                    if not _is_github_download_url(download_url):
                        logger.warning("Skipping %s: download_url points outside GitHub", entry_path)
                        continue
                    dl_req = Request(
                        download_url,
                        headers={"Authorization": f"Bearer {token}", "User-Agent": _github_user_agent()},
                        method="GET",
                    )
                    try:
                        with urlopen_same_origin_headers(dl_req, timeout=t) as dl_resp:
                            raw_content = dl_resp.read()
                        text = raw_content.decode("utf-8")
                    except (HTTPError, URLError, UnicodeDecodeError):
                        logger.debug("Skipping non-downloadable/binary file: %s", entry_path)
                        continue

                if text is not None:
                    file_size = len(text.encode("utf-8"))
                    if total_bytes + file_size > max_total_bytes:
                        logger.warning(
                            "Remote skill directory fetch hit byte limit (%d + %d > %d) for %s/%s",
                            total_bytes,
                            file_size,
                            max_total_bytes,
                            repo_s,
                            dir_path,
                        )
                        return
                    rel_key = f"{rel_prefix}{entry_name}"
                    total_bytes += file_size
                    files[rel_key] = text

    _fetch_dir(path_s, "")
    logger.info(
        "Fetched remote skill directory provider=github repo=%s path=%s ref=%s (%d files, %d bytes)",
        repo_s,
        path_s,
        ref or "HEAD",
        len(files),
        total_bytes,
    )
    return files
