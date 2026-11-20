"""``clone`` tool -- make a git repository available for local operations."""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, urlsplit

from abt.infra.io.repo_lock import MAX_REPO_NAME_BYTES, acquire_repo_lock, release_repo_lock
from abt.infra.io.workspace import get_repos_root
from abt.integrations._subprocess_env import blocked_transport_message, git_gh_subprocess_env
from abt.log import get_logger
from abt.packages.tool_exec import option_like_error
from langchain_core.tools import tool

if TYPE_CHECKING:
    pass

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

_OWNER_NAME_SEP = "___"  # triple underscore separator for owner/name encoding


def _repos_root() -> Path:
    """Shared bare-clone cache: ``<workspace>/target/repos/.bare/``.

    Lives under target/ (build artifact). In stateless mode this is
    inside a temp dir — cache is lost between runs but correctness is
    preserved (re-clone on miss). Within a single abt watch process,
    TTL skips redundant fetches regardless.
    """
    from abt.infra.io.workspace import get_run_results_dir

    return get_run_results_dir().parent / "repos" / ".bare"


def _worktree_root() -> Path:
    """Worktree directory. Delegates to :func:`abt.infra.io.workspace.get_repos_root` —
    the read/investigation tools in ``tool_exec.py`` (``repo_search``/``file_read``/etc.)
    must resolve to this exact same directory, or a node other than the one that ran
    ``clone`` can't find the repo it just checked out.
    """
    return get_repos_root()


_NAME_PART = re.compile(r"[A-Za-z0-9_.-]+")
_HOST = re.compile(r"[a-z0-9.-]+")
_GITHUB_HOST = "github.com"
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def _is_shorthand(repo: str) -> bool:
    owner, _, name = repo.partition("/")
    return all(p not in (".", "..") and _NAME_PART.fullmatch(p) for p in (owner, name))


def _echo(repo: str) -> str:
    """``repo`` as it may appear in an error: no userinfo (for any scheme), query or fragment, and short.

    The text goes back to the model and into logs, and a refused URL is exactly where a secret may sit.
    """
    head = re.split(r"[?#]", repo, maxsplit=1)[0]
    if "@" in head:
        scheme = _SCHEME.match(head)
        head = (scheme.group(0) if scheme else "") + head.rpartition("@")[2]
    return head if len(head) <= 120 else f"{head[:120]}..."


def _parse_https(repo: str) -> SplitResult | None:
    try:
        parts = urlsplit(repo)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or re.search(r"\s", repo):
        return None
    return parts


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one carries: IPv4-mapped, 6to4, Teredo, NAT64 (64:ff9b::/96), or IPv4-compatible."""
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if ip.sixtofour:
        return ip.sixtofour
    if ip.teredo:
        return ip.teredo[1]
    if ip in _NAT64 or int(ip) < 2**32:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _is_internal_host(host: str) -> bool:
    """``localhost``, or an address that is not globally routable (loopback, link-local, private, reserved),
    including one that an IPv6 address embeds.

    Hostnames are not resolved here: one that points at a private address (``10.0.0.1.nip.io``) is a matter for
    the network policy of the machine abt runs on.
    """
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Spellings such as 2130706433, 127.1 or 0x7f.1 are still addresses to the resolver.
        last = host.rsplit(".", 1)[-1]
        return last.isdigit() or last.startswith("0x")
    embedded = _embedded_ipv4(ip) if isinstance(ip, ipaddress.IPv6Address) else None
    return not ip.is_global or (embedded is not None and not embedded.is_global)


def _clone_source_error(repo: str) -> str | None:
    """Refuse a ``repo`` that is not ``owner/name`` or a plain public ``https://`` URL.

    The model chooses ``repo``, and git also clones local paths and ``file://`` (any repository the abt user can
    read becomes browsable under the repos directory) and ssh addresses. ``http://`` sends the request in clear.
    A ``user:token@`` part would be stored in the bare cache's config and echoed in errors. A query or fragment
    is not part of the repository's identity. An address inside the host's network would make it talk to
    internal services, and the error text would tell the model which ones answer.
    """
    if _is_shorthand(repo):
        return None
    parts = _parse_https(repo)
    host = parts.hostname if parts else ""
    if parts is None or not (_HOST.fullmatch(host) or ":" in host):
        return (
            f"[ERROR] git_clone accepts owner/name or an https:// URL, got {_echo(repo)!r}. "
            "Local paths, file://, http:// and ssh addresses are refused."
        )
    if "@" in parts.netloc:
        return (
            f"[ERROR] git_clone refuses a URL with credentials in it, got {_echo(repo)!r}. "
            "Pass the plain https:// URL; abt supplies the GitHub token itself."
        )
    if "?" in repo or "#" in repo:
        return f"[ERROR] git_clone refuses a URL with a query string or fragment, got {_echo(repo)!r}."
    if any(seg in (".", "..") for seg in parts.path.split("/")):
        return f"[ERROR] git_clone refuses a URL with '.' or '..' in its path, got {_echo(repo)!r}."
    if _is_internal_host(host):
        return f"[ERROR] git_clone refuses {host!r}: localhost and private, loopback or link-local addresses are not cloned."
    return None


def _canonical_url(repo: str) -> str:
    """The URL that is cloned, and the one the clone name derives from, so two spellings of one URL share a
    cache and two different URLs never do. ``repo`` has passed :func:`_clone_source_error`."""
    repo = repo.strip()
    if _is_shorthand(repo):
        return f"https://{_GITHUB_HOST}/{repo.removesuffix('.git')}.git"
    parts = urlsplit(repo)
    host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname
    port = f":{parts.port}" if parts.port not in (None, 443) else ""
    path = "/".join(seg for seg in parts.path.split("/") if seg)
    return f"https://{host}{port}/{path}" if path else f"https://{host}{port}"


def _hashed_name(url: str) -> str:
    """A name for a URL that has no readable one: a slug plus a hash of the URL, within the length
    ``resolve_repo_dir`` accepts. ``@@`` appears in no other kind of name."""
    digest = hashlib.sha256(url.encode()).hexdigest()[:12]
    slug = re.sub(r"[^a-zA-Z0-9_.-]", "-", url).strip("-")[: MAX_REPO_NAME_BYTES - len(digest) - 2]
    return f"{slug}@@{digest}"


def _url_to_repo_name(repo: str) -> str:
    """Convert ``owner/name`` or an ``https://`` URL to the directory name every tool then takes as ``repo_name``.

    The name keys both the bare cache and the worktree, so it must tell hosts apart: ``https://a.example/o/n``
    and ``https://b.example/o/n`` are different repositories. GitHub, which ``owner/name`` also means, keeps the
    short ``owner___name``; any other host is a prefix, ``host@owner___name``. ``@`` is outside the
    ``owner/name`` alphabet, so a URL on a host named like an owner cannot take a GitHub clone's name. A name that
    would be ambiguous (a part containing ``___``, starting or ending with ``_``, or other characters) or longer than ``resolve_repo_dir``
    accepts becomes a slug plus a hash of the URL.
    """
    url = _canonical_url(repo)
    parts = urlsplit(url)
    host = parts.hostname or ""
    segments = [seg for seg in parts.path.split("/") if seg]
    if segments:
        segments[-1] = segments[-1].removesuffix(".git")
    # A segment that starts or ends with "_" would make the "___" joiner ambiguous (group_/team and group/_team).
    if segments and all(
        _NAME_PART.fullmatch(seg) and _OWNER_NAME_SEP not in seg and not seg.startswith("_") and not seg.endswith("_")
        for seg in segments
    ):
        if host == _GITHUB_HOST and len(segments) == 2:
            name = _OWNER_NAME_SEP.join(segments)
        elif _HOST.fullmatch(host):
            name = f"{host}{f'+{parts.port}' if parts.port else ''}@{_OWNER_NAME_SEP.join(segments)}"
        else:
            return _hashed_name(url)
        if len(name.encode()) <= MAX_REPO_NAME_BYTES:
            return name
    return _hashed_name(url)


# ---------------------------------------------------------------------------
# Locking (portable, zero deps -- atomic mkdir; shared with read tools via
# abt.infra.io.repo_lock, see that module's docstring for why)
# ---------------------------------------------------------------------------

_CLONE_TIMEOUT = float(os.environ.get("ABT_GIT_CLONE_TIMEOUT", "120"))
_TIMEOUT_RC = 124  # coreutils `timeout` exit code
_CACHE_TTL_SECONDS = float(os.environ.get("ABT_GIT_CACHE_TTL", "30"))


def _default_clone_depth() -> int:
    """Default clone depth (1 = shallow). Override with ``ABT_GIT_CLONE_DEPTH``."""
    raw = os.environ.get("ABT_GIT_CLONE_DEPTH", "1").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 1


def _acquire_lock(repos_root: Path, repo_name: str, *, timeout: float | None = None) -> Path:
    return acquire_repo_lock(repos_root, repo_name, timeout=timeout)


def _release_lock(lock_dir: Path) -> None:
    release_repo_lock(lock_dir)


# ---------------------------------------------------------------------------
# Git operations
# ---------------------------------------------------------------------------


def _run(cmd: list[str], *, cwd: str | None = None, timeout: float = _CLONE_TIMEOUT) -> tuple[int, str, str]:
    env = git_gh_subprocess_env(program=cmd[0], args=cmd[1:])
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env, errors="replace")
    except FileNotFoundError:
        return 1, "", f"Command not found: {cmd[0]!r}. Is it installed and on PATH?"
    except subprocess.TimeoutExpired:
        return (
            _TIMEOUT_RC,
            "",
            f"{' '.join(cmd[:2])} timed out after {timeout:g}s (try depth=1 or since=... for a smaller clone)",
        )
    return r.returncode, r.stdout, r.stderr


def _validate_since(since: str) -> None:
    """Raise ValueError if *since* is unsafe to pass to git as ``--shallow-since``."""
    if since.strip().startswith("-"):
        raise ValueError(
            f"since {since!r} starts with '-' and would be interpreted as a git flag. "
            "Use a date expression such as '7 weeks ago' or '2026-01-01'."
        )


def _validate_sparse_paths(sparse_paths: list[str]) -> None:
    """Raise ValueError if any sparse path is unsafe to pass to git."""
    for p in sparse_paths:
        if p.startswith("-"):
            raise ValueError(
                f"sparse_paths entry {p!r} starts with '-' and would be interpreted as a git flag. "
                "All paths must be relative and not start with '-'."
            )
        if os.path.isabs(p):
            raise ValueError(f"sparse_paths entry {p!r} is an absolute path. Use relative paths only.")
        if ".." in p.replace("\\", "/").split("/"):
            raise ValueError(f"sparse_paths entry {p!r} contains '..'. Path traversal is not allowed.")


_DEFAULT_BRANCH = "main"
_FALLBACK_BRANCHES = ("master",)


def _detect_default_branch(url: str) -> str | None:
    """Query the remote for its HEAD symref to discover the default branch.

    Returns the short branch name (e.g. ``"main"`` or ``"master"``) or ``None``
    on failure (network error, auth, non-git URL).  Lightweight — no data is
    downloaded.
    """
    rc, out, _ = _run(["git", "ls-remote", "--symref", "--", url, "HEAD"], timeout=15)
    if rc != 0:
        return None
    for line in out.splitlines():
        if line.startswith("ref: refs/heads/"):
            return line.split("refs/heads/", 1)[1].split()[0]
    return None


def _resolve_branch(url: str, requested: str) -> str:
    """If *requested* is the compile-time default, probe the remote first.

    When the caller didn't override ``branch`` (still ``"main"``), many older
    repositories use ``master``.  Rather than failing and forcing the LLM to
    retry, detect the real default branch with a single ``ls-remote`` call.
    When the caller explicitly set a branch, trust it.
    """
    if requested != _DEFAULT_BRANCH:
        return requested
    detected = _detect_default_branch(url)
    if detected:
        return detected
    return requested


# ---------------------------------------------------------------------------
# Wildcard expansion
# ---------------------------------------------------------------------------


def _expand_wildcard(owner: str, max_repos: int) -> list[str]:
    """Return ``owner/name`` strings from ``gh repo list``."""
    cmd = ["gh", "repo", "list", owner, "--json", "nameWithOwner", "--limit", str(max_repos + 1)]
    rc, out, err = _run(cmd, timeout=30)
    if rc != 0:
        raise RuntimeError(
            f"gh repo list {owner!r} failed (exit {rc}):\n{err or out}\n"
            "Ensure 'gh' is installed and authenticated (run: gh auth login)."
        )
    try:
        repos = [r["nameWithOwner"] for r in json.loads(out or "[]")]
    except (json.JSONDecodeError, KeyError) as exc:
        raise RuntimeError(f"Could not parse gh repo list output: {exc}\nRaw: {out[:500]}") from exc
    if len(repos) > max_repos:
        raise ValueError(
            f"owner/* wildcard matched {len(repos)} repositories (limit is {max_repos}). "
            f"Split the request into explicit repositories or a smaller owner scope. "
            f"Do NOT increase max_repos."
        )
    return repos


# ---------------------------------------------------------------------------
# Public tool
# ---------------------------------------------------------------------------


@tool(parse_docstring=True)
def git_clone(
    repo: str,
    branch: str = "main",
    depth: int | None = None,
    since: str | None = None,
    sparse_paths: list[str] | None = None,
    max_repos: int = 10,
) -> str:
    """Make a repository available for the git and gh tools; call it once per repo before any of them.

    Fetches the branch into a shared cache and rebuilds the working copy from it, so calling again refreshes the
    clone and discards local edits: call again only for another repo or branch. The result gives the repo_name
    that every other git_* and gh_* tool takes, and the repo is browsable under /workspace/repos/. Clones are
    shallow by default (one commit); git_log, git_diff and git_show deepen on demand, or use depth or since here.
    Tags are not supported as branch.

    Args:
        repo: owner/name (GitHub), owner/* to clone every repository of an owner (needs the gh CLI), or an https:// git URL. Local paths and other schemes are refused.
        branch: Branch to check out. Defaults to main; master is tried when main does not exist.
        depth: Commits of history to fetch. 1 (default) is shallow; 0 fetches everything, only worth it when blame or long history is needed.
        since: Fetch history back to this date or duration instead of a commit count, for example 7 weeks ago or 2026-01-01. Wins over depth. Merge commits can drop more than the date implies, so deepen if the oldest commit looks too recent.
        sparse_paths: Check out only these repo-relative paths, for a monorepo.
        max_repos: Repositories to clone for an owner/* wildcard, 1-50.
    """
    repo = repo.strip()
    # A model-supplied repo or branch that starts with "-" would be read by git as an option.
    if err := option_like_error("repo", repo) or option_like_error("branch", branch):
        return err
    sparse: list[str] = list(sparse_paths or [])
    if not 1 <= max_repos <= 50:
        return f"[ERROR] max_repos must be between 1 and 50, got {max_repos}."
    if depth is not None and depth < 0:
        return f"[ERROR] depth must be 0 or more (0 fetches full history), got {depth}."
    effective_depth = _default_clone_depth() if depth is None else depth
    since = since.strip() if since else None
    if since:
        _validate_since(since)

    # Expand wildcard
    if repo.endswith("/*"):
        owner = repo[:-2]
        if not _is_shorthand(f"{owner}/x"):
            return f"[ERROR] git_clone owner/* needs a plain owner name, got {_echo(owner)!r}."
        try:
            names = _expand_wildcard(owner, max_repos)
        except (RuntimeError, ValueError) as exc:
            return f"[ERROR] {exc}"
        if not names:
            return f"No repositories found for owner {owner!r}."
        results: list[str] = []
        for name in names:
            result = _clone_single(name, branch=branch, depth=effective_depth, since=since, sparse_paths=sparse)
            results.append(result)
        return "\n\n".join(results)

    return _clone_single(repo, branch=branch, depth=effective_depth, since=since, sparse_paths=sparse)


def _format_clone_result(*, repo_name: str, branch: str, sparse_paths: list[str]) -> str:
    sparse_note = f" (sparse: {sparse_paths})" if sparse_paths else ""
    vfs_path = f"/workspace/repos/{repo_name}/"
    return (
        f"Ready: {repo_name} @ {branch}{sparse_note}\n"
        f"repo_name={repo_name!r}\n"
        f"Path: {vfs_path}\n"
        f"Do not call git_clone again unless you need another branch or repo. "
        f"Browse '{vfs_path}' with read_file/ls, or use git_repo_search, git_file_read and git_log with this repo_name."
    )


def _ref_exists(bare_dir: Path, ref: str) -> bool:
    """True if *ref* resolves in the bare clone (e.g. ``origin/main``)."""
    rc, _, _ = _run(["git", "rev-parse", "--verify", ref], cwd=str(bare_dir))
    return rc == 0


_BOUND_MARKER_NAME = "abt-clone-bound.json"


def _bound_marker_path(bare_dir: Path) -> Path:
    return bare_dir / _BOUND_MARKER_NAME


def _read_bound_marker(bare_dir: Path) -> tuple[int, str | None] | None:
    """Return the ``(depth, since)`` actually applied by the last successful
    clone/fetch, or ``None`` if no marker exists (e.g. cache predates this code)."""
    try:
        data = json.loads(_bound_marker_path(bare_dir).read_text())
        return data["depth"], data["since"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_bound_marker(bare_dir: Path, depth: int, since: str | None) -> None:
    """Record the ``(depth, since)`` actually applied (after any empty-window
    fallback), so a later, broader request doesn't silently reuse a too-narrow cache."""
    with contextlib.suppress(OSError):  # best-effort; missing marker just makes freshness check conservative
        _bound_marker_path(bare_dir).write_text(json.dumps({"depth": depth, "since": since}))


def _cache_is_fresh(bare_dir: Path, branch: str, depth: int, since: str | None) -> bool:
    """True if the bare cache was fetched within TTL, refs/heads/<branch> exists, and its
    last-applied bound covers what's being requested now.

    Checking only FETCH_HEAD mtime is insufficient: a failed clone writes
    FETCH_HEAD before exiting, leaving a ref-less bare dir that looks fresh.
    Verifying the ref prevents the TTL from returning a poisoned cache.

    Checks ``refs/heads/<branch>``, not ``origin/<branch>``: a bare clone never
    creates ``refs/remotes/origin/*`` (verified empirically -- true with or
    without ``--single-branch``), so checking ``origin/<branch>`` here always
    failed and this fast path never actually engaged. See ``_fetch_refspec``
    for the matching fix on the fetch side.

    The bound comparison is an exact match on ``(depth, since)``, not a "is the
    cached bound at least as broad" comparison: depth (commit count) and since
    (a date/duration string) aren't reliably comparable to each other, and two
    different since strings can't be compared without resolving them, which is
    fragile across platforms. Exact match is conservative but correct -- any
    mismatch just costs an extra fetch, whereas a wrong "broad enough" guess
    would silently under-fetch.
    """
    fetch_head = bare_dir / "FETCH_HEAD"
    if not fetch_head.exists():
        return False
    age = time.time() - fetch_head.stat().st_mtime
    if age >= _CACHE_TTL_SECONDS:
        return False
    if not _ref_exists(bare_dir, f"refs/heads/{branch}"):
        return False
    return _read_bound_marker(bare_dir) == (depth, since)


def _shallow_boundary_args(depth: int, since: str | None) -> list[str]:
    """Build the shallow-boundary flags shared by ``git clone`` and ``git fetch``.

    ``--depth`` and ``--shallow-since`` are mutually exclusive at the git
    protocol level (``deepen`` and ``deepen-since`` cannot be used together),
    so *since* always takes precedence over *depth* when both are set.
    """
    if since:
        return ["--shallow-since", since]
    if depth > 0:
        return ["--depth", str(depth)]
    return []


def _clone_boundary_args(depth: int, since: str | None) -> list[str]:
    """Boundary flags for ``git clone``, which also needs ``--single-branch``.

    ``--depth`` implies ``--single-branch``; ``--shallow-since`` does not (per
    ``git help clone``), so it's added explicitly to avoid fetching every
    branch's history back to the cutoff date. ``git fetch`` has no such option
    (it already fetches only the refspec it is given), so it must not use this.
    """
    boundary = _shallow_boundary_args(depth, since)
    return [*boundary, "--single-branch"] if boundary else []


# Message-matched, not error-code-matched: this is unofficial/undocumented git/GitHub
# server behavior (see docstring below), so a future wording change upstream could
# silently stop the fallback from triggering. No test guards against that drift --
# if the empty-window fallback stops firing, check whether this string still matches
# actual git/GitHub stderr before assuming the underlying bug was fixed upstream.
_SHALLOW_SINCE_EMPTY_WINDOW_ERR = "error processing shallow info"


def _is_shallow_since_empty_window(since: str | None, err: str) -> bool:
    """True if *err* is git/GitHub's shallow-negotiation bug for an empty ``since`` window.

    When ``--shallow-since`` requests a date after the branch's last commit (no commits
    satisfy the boundary), git errors out with a cryptic ``fatal: error processing shallow
    info: 4`` instead of returning a clean empty-but-valid shallow clone. Verified against
    github.com; not documented behavior, so match on the message rather than assuming intent.
    """
    return bool(since) and _SHALLOW_SINCE_EMPTY_WINDOW_ERR in err


def _try_bare_clone(
    url: str, branch: str, depth: int, since: str | None, *, cwd: Path, bare_dir: Path
) -> tuple[int, str, bool]:
    """``git clone --bare``, falling back to ``depth=1`` once if *since* hits an empty window.

    Returns ``(rc, err, fell_back)`` -- *fell_back* tells the caller the empty-window
    retry engaged, so it can record the bound that was actually applied (``depth=1,
    since=None``) rather than the one that was requested and failed.
    """
    cmd = [
        "git",
        "clone",
        "--bare",
        *_clone_boundary_args(depth, since),
        "--branch",
        branch,
        "--",
        url,
        str(bare_dir),
    ]
    rc, _, err = _run(cmd, cwd=str(cwd))
    if rc != 0 and _is_shallow_since_empty_window(since, err):
        logger.warning(
            "[clone] since=%r matched no commits on %s (git shallow-info bug), falling back to depth=1",
            since,
            branch,
        )
        shutil.rmtree(bare_dir, ignore_errors=True)
        cmd = [
            "git",
            "clone",
            "--bare",
            "--depth",
            "1",
            "--single-branch",
            "--branch",
            branch,
            "--",
            url,
            str(bare_dir),
        ]
        rc, _, err = _run(cmd, cwd=str(cwd))
        return rc, err, rc == 0
    return rc, err, False


def _fetch_refspec(branch: str) -> str:
    """Force-update refspec so a plain ``git fetch origin <branch>`` actually advances

    ``refs/heads/<branch>`` in the bare cache.

    A bare clone never configures ``remote.origin.fetch`` (verified empirically: no
    ``refs/remotes/origin/*`` is ever created, with or without ``--single-branch``), so
    a fetch with a bare branch name as the refspec only updates ``FETCH_HEAD`` -- the
    local ``refs/heads/<branch>`` this cache (and every worktree checked out from it)
    actually reads never moves. The explicit forced destination fixes that; force is
    safe here because bare repos have no working tree and nothing else writes to this
    ref locally.
    """
    return f"+refs/heads/{branch}:refs/heads/{branch}"


def _try_fetch(depth: int, since: str | None, branch: str, *, cwd: Path) -> tuple[int, str, bool]:
    """``git fetch``, falling back to ``depth=1`` once if *since* hits an empty window.

    Returns ``(rc, err, fell_back)`` -- see :func:`_try_bare_clone` for what *fell_back* means.
    """
    cmd = ["git", "fetch", "--quiet", *_shallow_boundary_args(depth, since), "origin", _fetch_refspec(branch)]
    rc, _, err = _run(cmd, cwd=str(cwd))
    if rc != 0 and _is_shallow_since_empty_window(since, err):
        logger.warning(
            "[clone] since=%r matched no commits on %s (git shallow-info bug), falling back to depth=1",
            since,
            branch,
        )
        cmd = ["git", "fetch", "--quiet", "--depth", "1", "origin", _fetch_refspec(branch)]
        rc, _, err = _run(cmd, cwd=str(cwd))
        return rc, err, rc == 0
    return rc, err, False


def _raise_if_fetch_timed_out(rc: int, err: str) -> None:
    """A timeout says nothing about the branch or the cache's health, so neither retry nor re-clone.

    Re-cloning would also discard a good cache just to wait out the same timeout again.
    """
    if rc == _TIMEOUT_RC:
        raise RuntimeError(f"git fetch failed: {err}")


def _ensure_bare_cache(
    repo: str, repo_name: str, *, branch: str, depth: int, since: str | None = None
) -> tuple[Path, str]:
    """Ensure a bare clone exists in shared cache. Returns (bare_dir, resolved_branch).

    Fast path: if cache was fetched within TTL, refs/heads/<branch> exists, and its
    recorded bound matches (depth, since), skip lock + network entirely. This
    eliminates lock contention when fast-firing watch events all clone the same
    repo within seconds of each other. A bound mismatch (or no marker) always
    falls through to a real fetch/clone -- see _cache_is_fresh / _write_bound_marker.
    """
    repos_root = _repos_root()
    bare_dir = repos_root / repo_name

    if _cache_is_fresh(bare_dir, branch, depth, since):
        logger.info("[clone] cache fresh (TTL) %s, skipping fetch", repo_name)
        return bare_dir, branch

    lock_dir = _acquire_lock(repos_root, repo_name)
    try:
        is_bare = bare_dir.is_dir() and (bare_dir / "HEAD").exists()
        if is_bare:
            if _cache_is_fresh(bare_dir, branch, depth, since):
                return bare_dir, branch
            logger.info("[clone] cache hit %s, fetching branch=%s", repo_name, branch)
            rc, err, fell_back = _try_fetch(depth, since, branch, cwd=bare_dir)
            _raise_if_fetch_timed_out(rc, err)
            if rc != 0 and branch == _DEFAULT_BRANCH:
                for fallback in _FALLBACK_BRANCHES:
                    rc2, err2, fell_back = _try_fetch(depth, since, fallback, cwd=bare_dir)
                    _raise_if_fetch_timed_out(rc2, err2)
                    if rc2 == 0:
                        branch = fallback
                        rc = rc2
                        break
                else:
                    logger.warning("[clone] fetch failed, re-cloning cache: %s", err)
                    shutil.rmtree(bare_dir, ignore_errors=True)
                    is_bare = False
            elif rc != 0:
                logger.warning("[clone] fetch failed, re-cloning cache: %s", err)
                shutil.rmtree(bare_dir, ignore_errors=True)
                is_bare = False
            if is_bare and rc == 0:
                applied_depth, applied_since = (1, None) if fell_back else (depth, since)
                _write_bound_marker(bare_dir, applied_depth, applied_since)
        if not is_bare:
            if bare_dir.exists():
                shutil.rmtree(bare_dir)
            url = _resolve_clone_url(repo)
            branch = _resolve_branch(url, branch)
            logger.info(
                "[clone] bare clone %s → cache/%s (branch=%s depth=%d since=%s)", url, repo_name, branch, depth, since
            )
            rc, err, fell_back = _try_bare_clone(url, branch, depth, since, cwd=repos_root, bare_dir=bare_dir)
            if rc != 0:
                if "No space left on device" in err:
                    shutil.rmtree(bare_dir, ignore_errors=True)
                    raise RuntimeError(f"disk full cloning {repo!r} (try depth=1 for a shallower clone)")
                # A timeout says nothing about the branch; retrying another one just doubles the wait.
                if branch not in _FALLBACK_BRANCHES and rc != _TIMEOUT_RC:
                    for fallback in _FALLBACK_BRANCHES:
                        if bare_dir.exists():
                            shutil.rmtree(bare_dir, ignore_errors=True)
                        rc2, err2, fell_back = _try_bare_clone(
                            _resolve_clone_url(repo), fallback, depth, since, cwd=repos_root, bare_dir=bare_dir
                        )
                        if rc2 == 0:
                            branch = fallback
                            rc = rc2
                            break
                        if "No space left on device" in err2:
                            shutil.rmtree(bare_dir, ignore_errors=True)
                            raise RuntimeError(f"disk full cloning {repo!r} (try depth=1 for a shallower clone)")
                    else:
                        shutil.rmtree(bare_dir, ignore_errors=True)
                        raise RuntimeError(f"git clone --bare failed: {err}")
                else:
                    # A killed clone leaves a partial dir that looks like a cache.
                    shutil.rmtree(bare_dir, ignore_errors=True)
                    raise RuntimeError(f"git clone --bare failed: {err}")
            if rc == 0:
                applied_depth, applied_since = (1, None) if fell_back else (depth, since)
                _write_bound_marker(bare_dir, applied_depth, applied_since)
        _run(["git", "worktree", "prune"], cwd=str(bare_dir))
    finally:
        _release_lock(lock_dir)
    return bare_dir, branch


def _resolve_branch_ref(bare_dir: Path, branch: str) -> str | None:
    """Return whichever of ``origin/<branch>`` / ``<branch>`` resolves in *bare_dir*.

    A plain ``git clone --bare`` (no explicit fetch refspec, as done here) writes the
    branch straight into ``refs/heads/<branch>`` — it does NOT create a
    ``refs/remotes/origin/<branch>`` ref the way a normal (non-bare) clone would.
    ``origin/<branch>`` therefore never resolves in these bare caches in practice;
    this mirrors the same two-step fallback :func:`_create_worktree` already uses
    for ``git worktree add`` so a ref-existence check agrees with what worktree
    creation itself would actually succeed against.
    """
    for ref in (f"origin/{branch}", branch):
        rc, _, _ = _run(["git", "rev-parse", "--verify", ref], cwd=str(bare_dir))
        if rc == 0:
            return ref
    return None


def _worktree_already_current(wt_dir: Path, bare_dir: Path, branch: str) -> bool:
    """True if *wt_dir* is already a checkout of *bare_dir* at the current branch tip.

    Lets a retried/re-dispatched node skip the rebuild entirely when a sibling or
    earlier iteration in the same workflow run already produced a fresh worktree
    for this repo (see ``_worktree_root``'s workflow-scoping) — no point paying even
    the ~50ms rebuild cost, and it avoids a needless window where a concurrent
    sibling dispatch could observe the directory mid-rebuild.
    """
    if not (wt_dir / ".git").exists():
        return False
    rc_head, head, _ = _run(["git", "rev-parse", "HEAD"], cwd=str(wt_dir))
    if rc_head != 0:
        return False
    ref = _resolve_branch_ref(bare_dir, branch)
    if ref is None:
        return False
    rc_ref, ref_head, _ = _run(["git", "rev-parse", ref], cwd=str(bare_dir))
    if rc_ref != 0:
        return False
    return head.strip() == ref_head.strip()


def _create_worktree(bare_dir: Path, repo_name: str, branch: str, sparse_paths: list[str]) -> Path | None:
    """Create (or reuse) a worktree from the bare cache. Fast (~50ms, no network).

    Returns ``None`` instead of raising if both ``git worktree add`` attempts fail
    because ``bare_dir`` -- just confirmed to exist by the caller's ``_ensure_bare_cache``
    call -- is gone by the time this runs: a TOCTOU race with whatever deleted the
    workspace, not a real clone failure, so the caller can rebuild and retry.
    """

    wt_root = _worktree_root()
    wt_dir = wt_root / repo_name
    lock_dir = _acquire_lock(wt_root, repo_name)
    try:
        if not sparse_paths and _worktree_already_current(wt_dir, bare_dir, branch):
            logger.info(
                "[clone] worktree already current for %s, reusing (pid=%d thread=%s wt_dir=%s)",
                repo_name,
                os.getpid(),
                threading.current_thread().name,
                wt_dir,
            )
            return wt_dir

        if wt_dir.exists():
            shutil.rmtree(wt_dir)

        rc, _, err = _run(
            ["git", "worktree", "add", "--force", "--detach", str(wt_dir), f"origin/{branch}"],
            cwd=str(bare_dir),
        )
        if rc != 0:
            rc2, _, err2 = _run(
                ["git", "worktree", "add", "--force", "--detach", str(wt_dir), branch],
                cwd=str(bare_dir),
            )
            if rc2 != 0:
                if not bare_dir.is_dir():
                    return None
                raise RuntimeError(f"git worktree add failed: {err or err2}")

        if sparse_paths:
            _validate_sparse_paths(sparse_paths)
            rc_sparse, _, err_sparse = _run(["git", "sparse-checkout", "set", "--", *sparse_paths], cwd=str(wt_dir))
            if rc_sparse != 0:
                # The read tools resolve any directory holding a `.git`, so the full checkout must not outlive the error.
                shutil.rmtree(wt_dir, ignore_errors=True)
                raise RuntimeError(f"git sparse-checkout failed (exit {rc_sparse}): {err_sparse}")

        # `git worktree add` returned success, but production has shown this can
        # still leave the read tools unable to find the repo moments later. Verify
        # the worktree is actually there before telling the caller it's ready --
        # a loud [ERROR] here beats a silent lie that surfaces as a confusing
        # "not found" from a completely different tool call downstream.
        dotgit_exists = (wt_dir / ".git").exists()
        logger.info(
            "[clone] worktree created for %s (pid=%d thread=%s wt_dir=%s dotgit_exists=%s)",
            repo_name,
            os.getpid(),
            threading.current_thread().name,
            wt_dir,
            dotgit_exists,
        )
        if not dotgit_exists:
            raise RuntimeError(
                f"git worktree add for {repo_name!r} reported success (exit 0) but "
                f"{wt_dir}/.git does not exist immediately after. wt_root={wt_root}"
            )
        return wt_dir
    finally:
        _release_lock(lock_dir)


_CLONING_INTO = re.compile(r"Cloning into [^\n]*\n?")
_MISSING_BRANCH = re.compile(r"Remote branch (\S+) not found|couldn't find remote ref refs/heads/(\S+)")


def _clone_error_text(exc: BaseException) -> str:
    """Git's clone error without the "Cloning into <local path>" line, which names the host's directories,
    and with a missing branch said plainly."""
    # The line can follow a prefix ("git clone --bare failed: Cloning into …"), so match it anywhere.
    text = _CLONING_INTO.sub("", str(exc)).strip()
    if blocked := blocked_transport_message(text):
        return blocked
    if missing := _MISSING_BRANCH.search(text):
        name = missing.group(1) or missing.group(2)
        return f"branch {name!r} does not exist in that repository. Omit branch to use main (or master)."
    return text


def _clone_step(
    repo: str, repo_name: str, *, branch: str, depth: int, since: str | None, sparse_paths: list[str]
) -> str | None:
    """One clone attempt. Returns ``None`` (instead of an ``[ERROR]`` string) when
    ``_create_worktree`` reports the workspace vanished, so the caller retries."""
    try:
        bare_dir, resolved_branch = _ensure_bare_cache(repo, repo_name, branch=branch, depth=depth, since=since)
    except (RuntimeError, TimeoutError) as exc:
        return f"[ERROR] clone failed for {repo!r}: {_clone_error_text(exc)}"

    try:
        wt_dir = _create_worktree(bare_dir, repo_name, resolved_branch, sparse_paths)
    except (RuntimeError, TimeoutError) as exc:
        return f"[ERROR] worktree failed for {repo!r}: {exc}"
    if wt_dir is None:
        return None

    return _format_clone_result(repo_name=repo_name, branch=resolved_branch, sparse_paths=sparse_paths)


def _clone_single(repo: str, *, branch: str, depth: int, since: str | None, sparse_paths: list[str]) -> str:
    if err := _clone_source_error(repo):
        return err
    repo_name = _url_to_repo_name(repo)
    result = _clone_step(repo, repo_name, branch=branch, depth=depth, since=since, sparse_paths=sparse_paths)
    if result is None:
        logger.warning("[clone] workspace vanished for %s, retrying once", repo_name)
        result = _clone_step(repo, repo_name, branch=branch, depth=depth, since=since, sparse_paths=sparse_paths)
    return result or f"[ERROR] clone failed for {repo!r}: workspace kept vanishing"


def _resolve_clone_url(repo: str) -> str:
    """The canonical https URL for ``owner/name`` or an https URL."""
    return _canonical_url(repo)


__all__ = ["git_clone"]
