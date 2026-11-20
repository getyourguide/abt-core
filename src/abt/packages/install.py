"""Install declared packages into ``.abt_packages/``."""

from __future__ import annotations

import functools
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request

from abt.infra.concurrency import get_threads_budget
from abt.infra.http_redirect import urlopen_same_origin_headers
from abt.log import get_logger
from abt.packages.discovery import packages_base_dir
from abt.packages.lockfile import LockedPackage, compute_source_hash, load_package_lock, write_package_lock
from abt.packages.spec import (
    PackageDeclaration,
    check_requires_abt_core,
    installed_abt_core_version,
    load_abt_packages_spec,
    load_package_manifest,
    validate_git_revision,
    validate_git_url,
)

logger = get_logger(__name__)

ProgressCallback = Callable[[str, str], None]

_dest_lock = threading.Lock()

_MAX_TARBALL_BYTES = 200 * 1024 * 1024  # 200 MB cap


def _run_checked(cmd: list[str], *, cwd: str | None = None) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        msg = f"{' '.join(cmd)!r} exited with {r.returncode}"
        err = (r.stderr or "").strip()
        out = (r.stdout or "").strip()
        if err:
            msg += f". stderr: {err}"
        if out:
            msg += f". stdout: {out[:2000]}"
        raise ValueError(msg)
    return r.stdout


def _check_compat(dest: Path, *, label: str) -> None:
    manifest = load_package_manifest(dest)
    if not manifest:
        return
    package_id = str(manifest.get("name") or label).strip() or label
    check_requires_abt_core(
        manifest.get("requires-abt-core"), label=package_id, installed_version=installed_abt_core_version()
    )


def _sanitize_slug(value: str, replacement: str = "-") -> str:
    """Replace runs of non-slug characters with *replacement* and strip edges."""
    out: list[str] = []
    prev_replaced = False
    for c in value:
        if (c.isascii() and c.isalnum()) or c in "._-":
            out.append(c)
            prev_replaced = False
        elif not prev_replaced:
            out.append(replacement)
            prev_replaced = True
    return "".join(out).strip(replacement) or "package"


def _git_url_basename(url: str) -> str:
    path = urlparse(url).path.rstrip("/")
    base = path.split("/")[-1] if path else "package"
    return base[: -len(".git")] if base.endswith(".git") else base


class InvalidPackageName(ValueError):
    """A package name that is not a single plain directory name.

    Its own type so the tarball fast path, which falls back to git on any failure, can let it through.
    """


class ArchiveCommitMismatch(ValueError):
    """The archive served for a pinned commit is a different commit.

    Its own type for the same reason: a git fallback would hide a host serving other content.
    """


def _install_dir_name(dest_base: Path, decl: PackageDeclaration, *, preferred: str | None = None) -> Path:
    if preferred:
        name, origin = preferred, "from abt_package.yaml"
    elif decl.kind == "git" and decl.git_url:
        name, origin = _git_url_basename(decl.git_url), "taken from the git URL"
    elif decl.kind == "local" and decl.local_path:
        name, origin = Path(decl.local_path).name or "local_package", "taken from the local path"
    else:
        name, origin = "package", "default"
    slug = _sanitize_slug(name)
    if not _is_safe_dest_name(slug):
        label = decl.git_url or decl.local_path or "package"
        raise InvalidPackageName(
            f"Refusing to install package {label!r}: its name {name!r} ({origin}) is not a plain directory name. "
            "Set a plain `name:` in the package's abt_package.yaml."
        )
    return dest_base / slug


def _tarball_url(git_url: str, rev: str) -> str | None:
    """Return archive URL for GitHub/GitLab repos, or None for unsupported hosts."""
    parsed = urlparse(git_url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]

    if host == "github.com":
        return f"https://github.com{path}/archive/{rev}.tar.gz"
    if host == "gitlab.com":
        repo_name = path.split("/")[-1]
        return f"https://gitlab.com{path}/-/archive/{rev}/{repo_name}-{rev}.tar.gz"
    return None


def _download_and_extract_tarball(url: str, dest_dir: Path, *, token: str | None = None) -> str | None:
    """Download a tarball and extract into *dest_dir* (stripping the top-level directory).

    Returns the full commit id from the archive's pax global header, or ``None`` (nothing extracted) when it
    carries none. GitHub and GitLab write it there (``git archive``); the top-level directory only holds the
    requested ref, so a branch archive is ``repo-main``.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Refusing to fetch tarball from non-HTTP URL: {url}")
    headers: dict[str, str] = {}
    # The token is a GitHub credential: another host (gitlab.com) must never see it, and a redirect to a
    # different origin (GitHub answers with a codeload.github.com URL that carries its own temporary token) drops it.
    if token and (parsed.hostname or "").lower() == "github.com":
        headers["Authorization"] = f"token {token}"
    req = Request(url, headers=headers)  # noqa: S310
    with urlopen_same_origin_headers(req, timeout=60) as resp:
        data = resp.read(_MAX_TARBALL_BYTES + 1)
        if len(data) > _MAX_TARBALL_BYTES:
            raise ValueError(f"Tarball exceeds {_MAX_TARBALL_BYTES // (1024 * 1024)} MB limit")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        # Opening reads the first header, which is where the global pax header is parsed.
        commit = str(tar.pax_headers.get("comment", "")).strip().lower()
        if not _is_full_object_id(commit):
            return None
        members = tar.getmembers()
        if not members:
            raise ValueError(f"Tarball from {url} is empty")
        prefix = members[0].name.split("/")[0]

        def _strip_top_level(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
            # The ``data`` filter then rejects absolute/``..`` names, links leaving
            # *dest_dir*, device files and setuid bits.
            if not member.name.startswith(prefix + "/") or member.name == prefix + "/":
                return None
            stripped = member.replace(name=member.name[len(prefix) + 1 :], deep=False)
            return tarfile.data_filter(stripped, path)

        tar.extractall(dest_dir, filter=_strip_top_level)  # noqa: S202 -- members pass tarfile.data_filter
    return commit


@functools.lru_cache(maxsize=1)
def _resolve_github_token() -> str | None:
    """Resolve a GitHub token for private repo tarball downloads.

    Checks (in order): ABT_GIT_TOKEN, GITHUB_TOKEN, GH_TOKEN, then ``gh auth token``.
    Cached for the process lifetime (token doesn't change mid-run).
    """
    for var in ("ABT_GIT_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        token = os.environ.get(var, "").strip()
        if token:
            logger.debug("Using git token from %s", var)
            return token
    try:
        r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=False)  # noqa: S607
        if r.returncode == 0 and r.stdout.strip():
            logger.debug("Using git token from `gh auth token`")
            return r.stdout.strip()
    except FileNotFoundError:
        pass
    return None


def _try_tarball_install(
    dest_base: Path,
    decl: PackageDeclaration,
    *,
    rev: str,
    subdirectory: str | None = None,
) -> tuple[Path, str] | None:
    """Try tarball download. Returns ``(dest, commit_sha)`` on success, None on failure (caller falls back to git).

    The commit id comes from the archive itself, so no unauthenticated ``git ls-remote`` is needed and
    a private repo reachable only with a token still installs. An archive without one falls back to git,
    and an archive for a different commit than a full-id *rev* is an error.
    """
    assert decl.git_url is not None
    url = _tarball_url(decl.git_url, rev)
    if url is None:
        return None
    token = _resolve_github_token() if (urlparse(url).hostname or "").lower() == "github.com" else None
    try:
        with tempfile.TemporaryDirectory(prefix="abt-pkg-tar-") as tmp:
            extract_dir = Path(tmp) / "extracted"
            extract_dir.mkdir()
            commit = _download_and_extract_tarball(url, extract_dir, token=token)
            if commit is None:
                logger.info("Archive %s has no commit id, cloning", url)
                return None
            if _is_full_object_id(rev) and commit != rev.lower():
                raise ArchiveCommitMismatch(
                    f"{url} served commit {commit}, not the pinned {rev.lower()}. "
                    "Check the host or mirror; `abt deps --upgrade` re-resolves the revision."
                )
            src = (extract_dir / subdirectory) if subdirectory else extract_dir
            if subdirectory:
                try:
                    src.resolve().relative_to(extract_dir.resolve())
                except ValueError as exc:
                    raise ValueError(f"subdirectory {subdirectory!r} escapes the archive root") from exc
                if not src.is_dir():
                    raise ValueError(f"subdirectory {subdirectory!r} not found in archive at {rev!r}")
            _reject_escaping_symlinks(src)
            manifest = load_package_manifest(src)
            declared = str(manifest.get("name") or "").strip()
            preferred = declared or (src.name if subdirectory else None)
            dest = _install_dir_name(dest_base, decl, preferred=preferred)
            with _dest_lock:
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(src, dest, symlinks=True)
            logger.info("Installed via tarball: %s → %s", url, dest)
            return dest, commit
    except (InvalidPackageName, ArchiveCommitMismatch):
        raise
    except Exception as exc:
        logger.info("Tarball download failed, falling back to git clone: %s", exc)
        return None


def _install_git_whole_repo(dest_base: Path, decl: PackageDeclaration, *, rev: str) -> tuple[Path, str]:
    """Clone an entire git repo and check out *rev*. Returns ``(dest, resolved_sha)``."""
    assert decl.git_url is not None
    with tempfile.TemporaryDirectory(prefix="abt-pkg-") as tmp:
        clone_dir = Path(tmp) / "clone"
        if _looks_like_sha(rev):
            _run_checked(["git", "clone", "--", decl.git_url, str(clone_dir)])
        else:
            _run_checked(["git", "clone", "--depth=1", "--branch", rev, "--", decl.git_url, str(clone_dir)])
        _run_checked(["git", "-C", str(clone_dir), "checkout", "--end-of-options", rev])
        resolved_sha = _checked_out_sha(clone_dir, decl.git_url)
        _reject_escaping_symlinks(clone_dir)
        manifest = load_package_manifest(clone_dir)
        declared = str(manifest.get("name") or "").strip()
        preferred = declared if declared else None
        dest = _install_dir_name(dest_base, decl, preferred=preferred)
        with _dest_lock:
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(clone_dir, dest, symlinks=True, ignore=shutil.ignore_patterns(".git"))
    return dest, resolved_sha


_HEX_CHARS = frozenset("0123456789abcdef")


def _is_hex(value: str) -> bool:
    return all(c in _HEX_CHARS for c in value.lower())


def _looks_like_sha(rev: str) -> bool:
    """Return True when *rev* may be a commit id: 7-40 hex chars (SHA-1, possibly abbreviated) or 64 (SHA-256).

    Lengths in between are branch or tag names more often than ids, so they keep the shallow-clone path.
    """
    return (7 <= len(rev) <= 40 or len(rev) == 64) and _is_hex(rev)


def _is_full_object_id(value: str) -> bool:
    """True for a complete 40 (SHA-1) or 64 (SHA-256) hex commit id, the only thing the lock may pin."""
    return len(value) in (40, 64) and _is_hex(value)


def _checked_out_sha(clone_dir: Path, git_url: str) -> str:
    """Read back the commit a clone has checked out.

    Local, no extra network round-trip, so the lockfile can't drift from what was installed. Anything but a
    full id is an error: falling back to the requested ref would pin a moving branch name.
    """
    sha = (_run_checked(["git", "-C", str(clone_dir), "rev-parse", "HEAD"]) or "").strip()
    if not _is_full_object_id(sha):
        raise ValueError(f"Could not read the checked-out commit of {git_url} (git rev-parse HEAD gave {sha!r})")
    return sha.lower()


def _install_git_subdirectory(dest_base: Path, decl: PackageDeclaration, *, rev: str) -> tuple[Path, str]:
    """Clone a git repo into a temp dir, copy only *subdirectory* into ``.abt_packages/``.

    Returns ``(dest, resolved_sha)``.

    Cloning strategy:
    - Branch / tag (default): shallow clone (``--depth=1``) for speed.
    - Commit SHA: full clone required — most remotes refuse to serve arbitrary
      SHAs via shallow fetch, so we skip ``--depth`` entirely.
    """
    assert decl.git_url is not None
    assert decl.subdirectory is not None
    with tempfile.TemporaryDirectory(prefix="abt-pkg-") as tmp:
        clone_dir = Path(tmp) / "clone"
        if _looks_like_sha(rev):
            # Full clone so the SHA is guaranteed to be reachable.
            _run_checked(["git", "clone", "--", decl.git_url, str(clone_dir)])
        else:
            # Shallow clone on the default branch, then fetch the requested ref.
            _run_checked(["git", "clone", "--depth=1", "--", decl.git_url, str(clone_dir)])
            _run_checked(["git", "-C", str(clone_dir), "fetch", "--depth=1", "--", "origin", rev])
        _run_checked(["git", "-C", str(clone_dir), "checkout", "--end-of-options", rev])
        resolved_sha = _checked_out_sha(clone_dir, decl.git_url)
        src = clone_dir / decl.subdirectory
        # Safety: resolve and confirm the source is still inside the clone directory.
        try:
            src.resolve().relative_to(clone_dir.resolve())
        except ValueError as exc:
            raise ValueError(f"subdirectory {decl.subdirectory!r} escapes the clone root — aborting") from exc
        if not src.is_dir():
            raise ValueError(f"subdirectory {decl.subdirectory!r} not found in {decl.git_url} at revision {rev!r}")
        # Reject symlinks that escape the subdirectory root to prevent local file disclosure.
        _reject_escaping_symlinks(src)
        manifest = load_package_manifest(src)
        preferred = str(manifest.get("name") or src.name).strip() or None
        dest = _install_dir_name(dest_base, decl, preferred=preferred)
        with _dest_lock:
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest, symlinks=True)
    return dest, resolved_sha


def _reject_escaping_symlinks(root: Path) -> None:
    """Raise if any symlink under *root* resolves outside of it."""
    resolved_root = root.resolve()
    for path in root.rglob("*"):
        if path.is_symlink():
            try:
                target = path.resolve()
            except OSError as exc:
                raise ValueError(
                    f"Symlink {path.relative_to(root)} could not be resolved "
                    f"(dangling or inaccessible): {exc} — refusing to install"
                ) from exc
            try:
                target.relative_to(resolved_root)
            except ValueError as exc:
                raise ValueError(
                    f"Symlink {path.relative_to(root)} points outside the package root ({target}) — refusing to install"
                ) from exc


def _is_safe_dest_name(name: str) -> bool:
    """Reject anything but a single plain path component.

    ``dest_name`` comes from ``abt_packages.lock.yml``, which isn't trusted
    input — ``Path(dest_base) / dest_name`` would silently discard
    ``dest_base`` entirely if ``dest_name`` were absolute (e.g. ``/etc``), or
    escape it via ``..``.
    """
    return bool(name) and name not in (".", "..") and "/" not in name and "\\" not in name


def _install_git(
    dest_base: Path,
    decl: PackageDeclaration,
    *,
    effective_revision: str | None = None,
    on_progress: ProgressCallback | None = None,
) -> tuple[Path, str]:
    """Install a git package. Returns ``(dest, resolved_sha)``, the full commit id read from the archive or clone."""
    assert decl.git_url is not None
    label = decl.git_url
    if on_progress:
        on_progress(label, "starting")
    rev = effective_revision or (decl.revision or "").strip() or "main"
    # The lock file is not trusted input either: its resolved SHA reaches git as `rev` just like `revision:`.
    validate_git_url(decl.git_url)
    validate_git_revision(rev)
    tarball = _try_tarball_install(dest_base, decl, rev=rev, subdirectory=decl.subdirectory)
    if tarball is not None:
        dest, resolved_sha = tarball
    elif decl.subdirectory:
        dest, resolved_sha = _install_git_subdirectory(dest_base, decl, rev=rev)
    else:
        dest, resolved_sha = _install_git_whole_repo(dest_base, decl, rev=rev)
    _check_compat(dest, label=label)
    logger.info("Installed git package to %s", dest)
    if on_progress:
        on_progress(label, "done")
    return dest, resolved_sha


def _install_local(
    project_root: Path,
    dest_base: Path,
    decl: PackageDeclaration,
    *,
    on_progress: ProgressCallback | None = None,
) -> Path:
    assert decl.local_path is not None
    label = decl.local_path
    if on_progress:
        on_progress(label, "starting")
    src = (project_root / decl.local_path).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"local package path is not a directory: {src}")
    manifest = load_package_manifest(src)
    preferred = str(manifest.get("name") or src.name).strip() or None
    dest = _install_dir_name(dest_base, decl, preferred=preferred)
    with _dest_lock:
        if dest.is_symlink():
            dest.unlink()
        elif dest.exists():
            shutil.rmtree(dest)
        try:
            dest.symlink_to(src, target_is_directory=True)
        except OSError:
            shutil.copytree(src, dest)
    _check_compat(dest, label=label)
    logger.info("Linked local package to %s", dest)
    if on_progress:
        on_progress(label, "done")
    return dest


def install_declared_packages(
    project_root: Path,
    *,
    clean: bool = False,
    upgrade: bool = False,
    on_progress: ProgressCallback | None = None,
) -> list[Path]:
    """Clone / link packages from ``abt_packages.yml`` into the packages dir.

    The destination is ``<project_root>/.abt_packages`` by default, or the
    ``ABT_PACKAGES_DIR`` override — see :func:`~abt.packages.discovery.packages_base_dir`.

    Returns written paths (directories or symlinks). Git clones run in parallel
    up to the thread budget.

    Resolved commit SHAs for git packages are pinned in ``abt_packages.lock.yml``
    (mirrors dbt's ``package-lock.yml``): once written, a rerun with an unchanged
    ``abt_packages.yml`` reinstalls the exact same commit rather than re-resolving
    ``revision: main`` against whatever the branch tip currently is. Pass
    ``upgrade=True`` (``abt deps --upgrade``) to force fresh resolution.

    When the lock is valid and ``.abt_packages/<name>`` already exists from a
    prior run, the clone/download is skipped entirely (cache hit) — a repeated
    ``abt deps`` with nothing changed is a cheap no-op instead of a full reclone.
    """
    specs = load_abt_packages_spec(project_root)
    dest_base = packages_base_dir(project_root)
    # ABT_PACKAGES_DIR can point dest_base anywhere, so `clean` (abt deps --clean)
    # could otherwise `rmtree` a filesystem root or the project itself on a
    # misconfigured override. Refuse those two catastrophic cases before deleting.
    if clean and dest_base in (Path(dest_base.anchor), project_root.resolve()):
        raise ValueError(
            f"Refusing to clean packages dir {str(dest_base)!r}: it resolves to a "
            "filesystem root or the project root. Check ABT_PACKAGES_DIR."
        )
    if clean and dest_base.exists():
        if dest_base.is_symlink():
            dest_base.unlink()
        else:
            shutil.rmtree(dest_base)
    dest_base.mkdir(parents=True, exist_ok=True)

    if not specs:
        return []

    spec_path = project_root.resolve() / "abt_packages.yml"
    source_hash = compute_source_hash(spec_path.read_text(encoding="utf-8")) if spec_path.is_file() else ""
    existing_lock = None if upgrade else load_package_lock(project_root)
    lock_valid = existing_lock is not None and existing_lock.source_hash == source_hash

    workers = min(get_threads_budget(), len(specs))
    results: list[Path | None] = [None] * len(specs)
    resolved: list[LockedPackage | None] = [None] * len(specs)
    errors: list[tuple[str, Exception]] = []

    def _install_and_resolve(idx: int, decl: PackageDeclaration) -> Path:
        locked = (
            existing_lock.find(git_url=decl.git_url, subdirectory=decl.subdirectory)
            if lock_valid and decl.kind == "git" and decl.git_url and existing_lock is not None
            else None
        )
        # Only a full commit id pins anything: a branch name moves and an abbreviation isn't what git resolved.
        if locked and not _is_full_object_id(locked.resolved_sha):
            locked = None
        # Trusts a non-empty dest dir matches locked.resolved_sha, no content
        # hash check. Drifted? `abt deps --clean` or `--upgrade` forces a real reinstall.
        if locked and locked.dest_name and _is_safe_dest_name(locked.dest_name):
            cached_dest = dest_base / locked.dest_name
            if cached_dest.is_dir() and any(cached_dest.iterdir()):
                label = decl.git_url or "package"
                _check_compat(cached_dest, label=label)
                if on_progress:
                    on_progress(label, "cached")
                resolved[idx] = locked
                return cached_dest

        if decl.kind == "git" and decl.git_url:
            # With a lock this is the pinned commit, which the archive or clone must match, so what the
            # install read back is what gets locked.
            dest, sha = _install_git(
                dest_base,
                decl,
                effective_revision=locked.resolved_sha if locked else None,
                on_progress=on_progress,
            )
            resolved[idx] = LockedPackage(
                git_url=decl.git_url, subdirectory=decl.subdirectory, resolved_sha=sha, dest_name=dest.name
            )
            return dest
        if decl.kind == "local" and decl.local_path:
            return _install_local(project_root, dest_base, decl, on_progress=on_progress)
        raise ValueError(f"Unsupported package kind: {decl.kind}")

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="abt_deps") as pool:
        futures = {pool.submit(_install_and_resolve, idx, decl): idx for idx, decl in enumerate(specs)}
        for future in as_completed(futures):
            idx = futures[future]
            decl = specs[idx]
            pkg_label = decl.git_url or decl.local_path or "package"
            try:
                results[idx] = future.result()
            except Exception as exc:
                errors.append((pkg_label, exc))

    if errors:
        if len(errors) == 1:
            _label, exc = errors[0]
            raise exc
        msgs = [f"  - {label}: {exc}" for label, exc in errors]
        raise ValueError(f"{len(errors)} package(s) failed to install:\n" + "\n".join(msgs))

    locked_packages = [r for r in resolved if r is not None]
    if locked_packages:
        write_package_lock(project_root, source_hash=source_hash, packages=locked_packages)

    return [p for p in results if p is not None]


__all__ = ["install_declared_packages"]
