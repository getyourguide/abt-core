"""dbt-style partial parse cache: fingerprint inputs, reuse last manifest when unchanged.

Key properties:
- Fingerprint includes Python version + installed-plugin-set hash.
- Atomic write (write-to-temp + rename) prevents corruption on crash.
- ``CacheMiss`` / ``CacheHit`` diagnostic events logged with reason.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import stat
import subprocess
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import msgspec
import orjson

from abt.artifacts.models import SCHEMA_VERSION, WritableManifest
from abt.contracts.events import CacheHit, CacheMiss, emit
from abt.infra.io.atomic_write import atomic_write_bytes, atomic_write_text
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.profiles.models import ProfileTarget
    from abt.project import ProjectContext

logger = get_logger(__name__)

PARTIAL_PARSE_MSGPACK = "partial_parse.msgpack"
PARTIAL_PARSE_META = "partial_parse.meta.json"

try:
    _abt_version = importlib.metadata.version("abt-core")
except importlib.metadata.PackageNotFoundError:
    _abt_version = "0.0.0"

_python_version = platform.python_version()


# ── cache diagnostic events ──────────────────────────────────────────────────


class CacheEventKind(StrEnum):
    HIT = "cache_hit"
    MISS = "cache_miss"


def _log_cache_event(kind: CacheEventKind, reason: str) -> None:
    """Emit structured cache diagnostic via logger + EventBus."""
    if kind == CacheEventKind.HIT:
        logger.debug("partial_parse %s: %s", kind.value, reason)
        emit(CacheHit(fingerprint_prefix=reason[:32]))
    else:
        logger.info("partial_parse %s: %s", kind.value, reason)
        emit(CacheMiss(reason=reason))


#: Bump when what compile writes into a manifest changes without the manifest schema changing, so caches written
#: by earlier code are rejected instead of served (a cached manifest would keep the old content on every compile).
#: Also bump when compile starts rejecting a project it used to accept: a hit skips the validation phases.
_CACHE_REVISION = "7"


# ── plugin-set fingerprint ───────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def _installed_plugin_set_hash() -> str:
    """SHA256 over sorted installed abt.* entry-point names + versions.

    Changes when a plugin is installed, removed, or upgraded. This ensures the
    cached manifest is invalidated when the plugin landscape changes.
    """
    h = hashlib.sha256()
    try:
        all_eps = importlib.metadata.entry_points()
    except Exception:
        return ""
    abt_groups = sorted(g for g in {ep.group for ep in all_eps} if g.startswith("abt."))
    for group in abt_groups:
        for ep in sorted(all_eps.select(group=group), key=lambda e: e.name):
            h.update(f"{group}:{ep.name}={ep.value}\n".encode())
    # Include distribution versions for abt-related packages.
    try:
        for dist in sorted(importlib.metadata.distributions(), key=lambda d: d.name):
            if dist.name.startswith("abt"):
                h.update(f"{dist.name}=={dist.version}\n".encode())
    except Exception:
        logger.debug("Could not enumerate installed distributions for fingerprint", exc_info=True)
    return h.hexdigest()[:16]


# ── paths ────────────────────────────────────────────────────────────────────


def partial_parse_paths(workspace: Path) -> tuple[Path, Path]:
    target = workspace / "target"
    return target / PARTIAL_PARSE_MSGPACK, target / PARTIAL_PARSE_META


# ── fingerprint computation ──────────────────────────────────────────────────


def _scandir_recursive(directory: Path) -> list[Path]:
    """Walk *directory* recursively using os.scandir (avoids extra stat calls).

    Matches ``Path.rglob`` symlink semantics (used by discovery elsewhere): a
    symlinked directory is not recursed into (avoids cycles), but a symlinked
    *file* is included — its target's content still needs to invalidate the
    cache, since the repo relies on symlinked agents/prompts (e.g. git-sync
    rotation, local package installs).

    Raises OSError on permission errors so callers detect incomplete walks.
    Individual entries that fail stat are logged and skipped.
    """
    files: list[Path] = []
    with os.scandir(directory) as it:
        for entry in it:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    files.extend(_scandir_recursive(Path(entry.path)))
                elif entry.is_file(follow_symlinks=True):
                    files.append(Path(entry.path))
            except OSError:
                logger.debug("Skipping inaccessible path during fingerprint walk: %s", entry.path)
    return files


def _walk_fingerprint_files(
    project_root: Path,
    *,
    project_ctx: ProjectContext | None = None,
) -> list[Path]:
    """Paths whose content is hashed into the compile fingerprint.

    We walk every compile-relevant dir exposed by :class:`ProjectContext` (so the
    fingerprint follows ``paths:`` overrides in ``abt.yaml``) plus the top-level
    config files that shape compilation.
    """
    # Avoid a circular import at module load time.
    from abt.project import ProjectContext

    root = project_root.absolute()
    ctx = project_ctx if project_ctx is not None else ProjectContext.from_root(root)

    candidate_dirs: list[Path] = [
        ctx.agents_dir,
        ctx.prompts_dir,
        ctx.sources_dir,
        ctx.exposures_dir,
        ctx.retrievers_dir,
        ctx.transformers_dir,
        ctx.triggers_dir,
        ctx.mcps_dir,
        ctx.tests_dir,
        ctx.contracts_dir,
        ctx.few_shots_dir,
        ctx.tools_dir,
        ctx.providers_dir,
        ctx.handlers_dir,
        ctx.workflows_dir,
        root / "benchmarks",
        root / "context",
        root / "contexts",
        root / "schemas",
        root / "middlewares",
    ]
    candidate_dirs.extend(ctx.skills_dirs)
    candidate_dirs.extend(ctx.macros_dirs)
    candidate_dirs.extend(_package_and_external_dirs(root, ctx))

    files: list[Path] = []
    for d in candidate_dirs:
        try:
            resolved = d.resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        # No containment check: a `paths:` override (e.g. `agents: ../shared-agents`,
        # a normal monorepo pattern) is fully valid and discovered like any other
        # agents dir — it must contribute to the fingerprint too, or edits there
        # never invalidate the cache.
        try:
            files.extend(_scandir_recursive(resolved))
        except OSError as exc:
            logger.warning("Cannot walk %s for fingerprint (permission error: %s); forcing recompile", resolved, exc)
            return []

    config_files = (
        "abt.yaml",
        "abt.yml",
        "vars.yaml",
        "profiles.yaml",
        "profiles.yml",
        "abt_packages.yml",
        "abt_packages.yaml",
    )
    for name in config_files:
        p = root / name
        if p.is_file():
            files.append(p)
    # The loom registry lives at the monorepo root, above the project, and decides which
    # peer agents get injected — an edit there must not be served from the cache.
    from abt.loom.schema import find_loom_config

    loom_config = find_loom_config(root)
    if loom_config is not None:
        files.append(loom_config)
    return sorted(set(files), key=lambda x: str(x))


def _package_and_external_dirs(root: Path, ctx: ProjectContext) -> list[Path]:
    """Compile inputs outside the project's own ``paths:`` dirs.

    Installed ``.abt_packages/*`` (agents, context, macros, tools, …) and the vendored
    ``<external>/*/.claude/skills`` trees — both hidden from the dot-skipping walk otherwise.
    """
    from abt.packages.discovery import installed_package_roots

    dirs = list(installed_package_roots(root))
    if ctx.external_dir.is_dir():
        dirs.extend(sub / ".claude" / "skills" for sub in ctx.external_dir.iterdir() if sub.is_dir())
    return dirs


def env_fingerprint(names: list[str]) -> dict[str, str]:
    """``{name: sha256(current value)}`` for env vars a compile read (``"unset"`` when absent)."""
    out: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name)
        out[name] = "unset" if value is None else hashlib.sha256(value.encode()).hexdigest()
    return out


def profile_fingerprint_key(profile: ProfileTarget | None) -> str:
    """Stable identifier for the active profile/target.

    Included in the compile fingerprint because ``phase_finalize`` bakes the
    resolved model (``type``, ``model_id``, ``region``, ``temperature``,
    ``max_tokens``) into ``manifest.metadata.default_model``. Without this, a
    ``--target prod`` compile could reuse a cached manifest produced under
    ``--target dev`` and silently ship the wrong model.
    """
    if profile is None:
        return ""
    temp = getattr(profile, "temperature", None)
    parts = (
        ("type", str(getattr(profile, "type", ""))),
        ("model_id", str(getattr(profile, "model_id", ""))),
        ("region", str(getattr(profile, "region", ""))),
        ("temperature", f"{float(temp):.6g}" if temp is not None else ""),
        ("max_tokens", str(getattr(profile, "max_tokens", ""))),
    )
    return "|".join(f"{k}={v}" for k, v in parts)


def compile_context_key(
    *,
    cli_vars: dict[str, Any] | None,
    compile_selector: str | None,
    compile_prompt_stem: str | None,
    lazy: bool | None,
    live: bool,
    enrich_for_docs: bool,
    profile: ProfileTarget | None = None,
    checkpoint_execute: bool = False,
    checkpoint_is_first_turn: bool = True,
) -> str:
    """Hash of every compile input that is *not* a project source file.

    Covers: abt version, Python version, the installed plugin-set hash, compile
    mode, enrich flag, selector, prompt stem, lazy, ``cli_vars``, the active
    *profile* identity, and the ``execute``/``checkpoint.is_first_turn()`` Jinja
    globals (so a cached manifest from an earlier turn on the same thread is
    never reused once the checkpoint's first-turn state flips). Source-file
    content is tracked separately (see :func:`_walk_and_hash_source_files`) so
    a cache miss can report exactly which side changed.
    """
    h = hashlib.sha256()
    h.update(_CACHE_REVISION.encode())
    h.update(b"|")
    h.update(_abt_version.encode())
    h.update(b"|")
    h.update(_python_version.encode())
    h.update(b"|")
    h.update(_installed_plugin_set_hash().encode())
    h.update(b"|")
    h.update(b"live" if live else b"offline")
    h.update(b"|")
    h.update(b"1" if enrich_for_docs else b"0")
    h.update(b"|")
    h.update((compile_selector or "").encode())
    h.update(b"|")
    h.update((compile_prompt_stem or "").encode())
    h.update(b"|")
    h.update(repr(lazy).encode())
    h.update(b"|")
    h.update(profile_fingerprint_key(profile).encode())
    h.update(b"|")
    h.update(b"1" if checkpoint_execute else b"0")
    h.update(b"|")
    h.update(b"1" if checkpoint_is_first_turn else b"0")
    h.update(b"|")
    cv = cli_vars or {}
    h.update(orjson.dumps(cv, option=orjson.OPT_SORT_KEYS))
    return h.hexdigest()


def _walk_and_hash_source_files(
    project_root: Path,
    *,
    project_ctx: ProjectContext | None = None,
) -> dict[str, str]:
    """SHA256 of every compile-relevant source file, keyed by path relative to *project_root*.

    This single map *is* the source-file fingerprint: an exact cache hit/miss
    decision and the "what changed" diagnostic both come from comparing it
    against the map stored at write time — no separate mtime walk needed.
    """
    root = project_root.absolute()
    hashes: dict[str, str] = {}
    for p in _walk_fingerprint_files(root, project_ctx=project_ctx):
        try:
            # os.path.relpath (not Path.relative_to): a `paths:` override can point
            # outside root (see _walk_fingerprint_files), which relative_to would
            # raise ValueError on instead of producing a "../"-prefixed key.
            rel = os.path.relpath(p, root)
            with p.open("rb") as f:
                hashes[rel] = hashlib.file_digest(f, "sha256").hexdigest()
        except (OSError, ValueError):
            continue
    return hashes


def source_file_hashes(project_root: Path) -> dict[str, str]:
    """``{path relative to project_root: sha256}`` for every compile-relevant source file."""
    return _walk_and_hash_source_files(project_root)


def source_revision(project_root: Path) -> str:
    """Short digest of every compile-relevant source file: the same checkout gives the same id wherever it lives."""
    # Resolved: keys are relative to the root, so a symlinked root (git-sync's stable link) would key the same
    # files differently depending on which checkout it points at.
    files = _walk_and_hash_source_files(project_root.resolve())
    # Python writes these next to a tool when it imports it, so they differ per pod and over a pod's life.
    files = {key: digest for key, digest in files.items() if "__pycache__" not in Path(key).parts}
    return hashlib.sha256(orjson.dumps(files, option=orjson.OPT_SORT_KEYS)).hexdigest()[:12]


def compute_compile_fingerprint(
    project_root: Path,
    *,
    cli_vars: dict[str, Any] | None,
    compile_selector: str | None,
    compile_prompt_stem: str | None,
    lazy: bool | None,
    live: bool,
    enrich_for_docs: bool,
    profile: ProfileTarget | None = None,
    project_ctx: ProjectContext | None = None,
    checkpoint_execute: bool = False,
    checkpoint_is_first_turn: bool = True,
) -> str:
    """One hex digest identifying this exact compile (inputs + every source file's content).

    A convenience combinator over :func:`compile_context_key` and
    :func:`_walk_and_hash_source_files`, for callers that just want an opaque
    "did anything change" identity (e.g. a UI's cached ``manifest_hash``).
    The partial-parse cache itself (:func:`read_cached_manifest` /
    :func:`write_cached_manifest`) validates the two halves separately instead,
    so a cache miss can report which one changed.
    """
    context_key = compile_context_key(
        cli_vars=cli_vars,
        compile_selector=compile_selector,
        compile_prompt_stem=compile_prompt_stem,
        lazy=lazy,
        live=live,
        enrich_for_docs=enrich_for_docs,
        profile=profile,
        checkpoint_execute=checkpoint_execute,
        checkpoint_is_first_turn=checkpoint_is_first_turn,
    )
    files = _walk_and_hash_source_files(project_root, project_ctx=project_ctx)
    h = hashlib.sha256()
    h.update(context_key.encode())
    h.update(b"|")
    h.update(orjson.dumps(files, option=orjson.OPT_SORT_KEYS))
    return h.hexdigest()


# ── cache diagnostics ─────────────────────────────────────────────────────────


def _describe_file_changes(old_files: dict[str, str], new_files: dict[str, str]) -> str:
    """Best-effort hint about which files triggered cache invalidation.

    Pure dict diff over two already-computed ``{path: sha256}`` maps — no disk
    I/O. Reports modified, added, and deleted paths (capped for readability).
    """
    modified = sorted(k for k in old_files.keys() & new_files.keys() if old_files[k] != new_files[k])
    added = sorted(new_files.keys() - old_files.keys())
    deleted = sorted(old_files.keys() - new_files.keys())

    parts: list[str] = []
    if modified:
        parts.append(
            ", ".join(modified) + " modified"
            if len(modified) <= 2
            else f"{modified[0]} +{len(modified) - 1} more modified"
        )
    if added:
        parts.append(f"{added[0]} added" if len(added) == 1 else f"{len(added)} file(s) added")
    if deleted:
        parts.append(f"{deleted[0]} deleted" if len(deleted) == 1 else f"{len(deleted)} file(s) deleted")
    return "; ".join(parts)


# ── cache trust ──────────────────────────────────────────────────────────────

_POSIX = os.name == "posix"


def _untrusted_cache_reason(data_path: Path, meta_path: Path) -> str | None:
    """Why this cache pair cannot be trusted, or ``None``.

    ``data_sha256`` only ties the two files to each other; whoever writes the pair computes it. The manifest
    decoded from it is executed as is (prompts, tool lists, approvals, MCP commands), so a pair that someone
    other than this user could have written is recompiled from source instead. There are no POSIX owners or
    modes on Windows, where nothing is checked.
    """
    if not _POSIX:
        return None
    me = os.geteuid()
    try:
        for path in (data_path, meta_path):
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != me or st.st_mode & 0o022:
                return f"{path.name} is not a regular file of this user, or others can write it"
        directory = data_path.parent.stat()
        if directory.st_uid != me or directory.st_mode & 0o022:
            return f"{data_path.parent.name}/ is not owned by this user, or others can write it"
    except OSError as exc:
        return f"cannot stat the cache files: {exc}"
    return None


#: Verdicts of :func:`_git_distrust_reason` per cache location, so a warm start (every compile, run and watch
#: dispatch) does not fork git again. A verdict is only reused while the cache files are the very ones it was
#: given for (inode, mtime and size): a git-sync checkout that replaces them, or a project root link that moves to a
#: new checkout, is asked again. Only settled answers are kept: a git that timed out is asked again.
_git_verdicts: dict[str, tuple[tuple[tuple[int, int, int], ...], str | None]] = {}


def _ask_git(paths: tuple[Path, ...]) -> tuple[bool, str | None]:
    """``(settled, reason)``: why git says *paths* cannot be trusted, or ``None``.

    ``git ls-files`` reads the index and runs no hooks or filters; it prints the pathspecs that are tracked, so
    one tracked file is enough. The call ignores ``GIT_DIR``, ``GIT_INDEX_FILE`` and every other ``GIT_*``
    variable of the host, which could point it at an index that does not list the files. No git installed, or no
    repository around the cache, means nothing is tracked; any other failure (a corrupt index, a repository git
    refuses as owned by someone else) leaves the question open, and the cache is not trusted.
    """
    from abt.infra.subprocess_policy import scrubbed_env

    git = shutil.which("git")
    if git is None:
        return True, None
    env = {k: v for k, v in scrubbed_env().items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
    try:
        found = subprocess.run(  # noqa: S603  # fixed argv, no shell
            [git, "ls-files", "-z", "--", *(p.name for p in paths)],
            cwd=paths[0].parent,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"git could not be run to check it ({type(exc).__name__})"
    if found.returncode == 0:
        return True, "tracked by git" if found.stdout else None
    stderr = found.stderr.decode(errors="replace")
    if "not a git repository" in stderr:
        return True, None
    return (
        True,
        f"git could not check whether it is tracked ({stderr.strip().splitlines()[0] if stderr.strip() else found.returncode})",
    )


def _git_distrust_reason(paths: tuple[Path, ...]) -> str | None:
    try:
        stats = tuple(p.stat() for p in paths)
    except OSError:
        return _ask_git(paths)[1]
    signature = tuple((st.st_ino, st.st_mtime_ns, st.st_size) for st in stats)
    key = "\0".join(str(p) for p in paths)
    known = _git_verdicts.get(key)
    if known is not None and known[0] == signature:
        return known[1]
    settled, reason = _ask_git(paths)
    if settled:
        _git_verdicts[key] = (signature, reason)
    return reason


# ── cache read ───────────────────────────────────────────────────────────────


def read_cached_manifest(
    workspace: Path,
    project_root: Path,
    *,
    context_key: str,
    project_ctx: ProjectContext | None = None,
) -> WritableManifest | None:
    """Return manifest if the stored context key and source-file hashes both match, and msgpack decodes."""
    from abt.infra.env import partial_parse_cache_enabled

    if not partial_parse_cache_enabled():
        _log_cache_event(CacheEventKind.MISS, reason="partial_parse disabled")
        return None
    data_path, meta_path = partial_parse_paths(workspace)
    if not data_path.is_file() or not meta_path.is_file():
        _log_cache_event(CacheEventKind.MISS, reason="cache files not found")
        return None
    if distrust := _untrusted_cache_reason(data_path, meta_path):
        _log_cache_event(CacheEventKind.MISS, reason=f"cache not trusted: {distrust}")
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _log_cache_event(CacheEventKind.MISS, reason="meta file unreadable")
        return None
    if meta.get("schema_version") != SCHEMA_VERSION:
        _log_cache_event(
            CacheEventKind.MISS,
            reason=f"schema version changed: {meta.get('schema_version')} -> {SCHEMA_VERSION}",
        )
        return None
    if meta.get("context_key") != context_key:
        stored_abt_version = meta.get("abt_version")
        stored_python_version = meta.get("python_version")
        if stored_abt_version != _abt_version:
            reason = f"abt version changed: {stored_abt_version} -> {_abt_version}"
        elif stored_python_version != _python_version:
            reason = f"Python version changed: {stored_python_version} -> {_python_version}"
        else:
            reason = "compile inputs changed (selector, vars, profile, mode, or plugins)"
        _log_cache_event(CacheEventKind.MISS, reason=reason)
        return None
    stored_files = meta.get("files")
    current_files = _walk_and_hash_source_files(project_root, project_ctx=project_ctx)
    if not isinstance(stored_files, dict) or stored_files != current_files:
        changed_hint = _describe_file_changes(stored_files if isinstance(stored_files, dict) else {}, current_files)
        reason = f"source files changed ({changed_hint})" if changed_hint else "source files changed"
        _log_cache_event(CacheEventKind.MISS, reason=reason)
        return None
    stored_env = meta.get("env")
    if not isinstance(stored_env, dict):
        _log_cache_event(CacheEventKind.MISS, reason="env fingerprint missing")
        return None
    current_env = env_fingerprint(sorted(stored_env))
    if current_env != stored_env:
        changed = ", ".join(sorted(k for k in stored_env if current_env[k] != stored_env[k]))
        _log_cache_event(CacheEventKind.MISS, reason=f"env vars changed ({changed})")
        return None
    try:
        raw = data_path.read_bytes()
        # Meta and data are replaced in two steps, so a writer for another key can leave this meta
        # next to its own data; the digest rejects a pair that doesn't belong together.
        stored_digest = meta.get("data_sha256")
        if stored_digest is None:
            _log_cache_event(CacheEventKind.MISS, reason="meta has no data digest")
            return None
        if stored_digest != hashlib.sha256(raw).hexdigest():
            _log_cache_event(CacheEventKind.MISS, reason="cache data does not match its meta (concurrent write)")
            return None
        if distrust := _git_distrust_reason((data_path, meta_path)):
            _log_cache_event(CacheEventKind.MISS, reason=f"cache not trusted: {distrust}")
            return None
        payload = msgspec.msgpack.decode(raw, type=dict)
        manifest = WritableManifest.model_validate(payload)
    except Exception as exc:
        _log_cache_event(CacheEventKind.MISS, reason=f"msgpack decode failed: {exc}")
        return None
    _log_cache_event(CacheEventKind.HIT, reason=context_key)
    return manifest


# ── cache write (atomic) ─────────────────────────────────────────────────────


def write_cached_manifest(
    workspace: Path,
    project_root: Path,
    *,
    context_key: str,
    manifest: WritableManifest,
    project_ctx: ProjectContext | None = None,
) -> None:
    """Persist manifest + meta for next invocation.

    Each file is written atomically, so a crash mid-write never leaves a corrupt msgpack file.
    The two files are still replaced one after the other: overlapping writers (``abt watch`` dispatches
    with different vars share one cache slot) can leave one's meta next to another's data. The meta's
    ``data_sha256`` makes the reader treat that pair as a miss, so the cost is one extra compile that
    rewrites both, never a wrong manifest.
    """
    data_path, meta_path = partial_parse_paths(workspace)
    # A new directory is 0700 whatever the umask: at 0002 it would be 0775, and the reader rejects that.
    data_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    payload = manifest.model_dump(mode="json")
    encoded = msgspec.msgpack.encode(payload)
    # 0600 even over an older 0644 cache: the data holds every resolved context body, and a cache that others can
    # write is rejected by the reader, so it would never be reused.
    atomic_write_bytes(data_path, encoded, mode=0o600)

    files = _walk_and_hash_source_files(project_root, project_ctx=project_ctx)
    meta_content = json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "context_key": context_key,
            "abt_version": _abt_version,
            "python_version": _python_version,
            "files": files,
            "env": env_fingerprint(manifest.metadata.env_vars),
            "data_sha256": hashlib.sha256(encoded).hexdigest(),
        },
        indent=2,
    )
    atomic_write_text(meta_path, meta_content, mode=0o600)
