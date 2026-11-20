"""Read-only tools the model uses to explore the framework docs and the project, and the path guards."""

from __future__ import annotations

from pathlib import Path

from langchain_core.tools import BaseTool, tool

from abt.infra.ignore import filter_discovered_paths
from abt.infra.llm.llm_helpers import truncate_text

#: Per-tool-result cap (docs and project files alike) — generous vs. the old blanket
#: inline caps since a tool result is only ever paid for a file the model chose to read.
_MAX_TOOL_RESULT_CHARS = 12_000

#: Lines per read_project_file call. Paging keeps each result small enough to read in full.
_READ_LINES = 400


def _framework_docs_dir() -> Path | None:
    """Root of this checkout's ``docs/`` tree, or ``None`` in an installation that doesn't
    ship it (the docs site is published separately, not bundled into the package)."""
    candidate = Path(__file__).resolve().parents[3] / "docs"
    return candidate if candidate.is_dir() else None


def _resolve_within(root: Path, rel_path: str) -> Path | None:
    """Resolve *rel_path* under *root*, or ``None`` if unsafe (absolute, ``..``, empty,
    or escaping *root*) — shared tail of :func:`_safe_doc_path` and :func:`safe_relative_target`.
    """
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        return None
    root_res = root.resolve()
    target = (root_res / rel).resolve()
    try:
        target.relative_to(root_res)
    except ValueError:
        return None
    return target


def _safe_doc_path(docs_dir: Path, rel_path: str) -> Path | None:
    """Resolve *rel_path* under *docs_dir*, or ``None`` if unsafe or outside it."""
    return _resolve_within(docs_dir, rel_path)


def _page_lines(lines: list[str], offset: int, limit: int) -> tuple[str, int]:
    """The text of one page of *lines* (1-based *offset*, at most *limit* lines and the character cap), and the
    number of the last line shown. A single line over the cap is cut to its start."""
    first = offset - 1
    shown: list[str] = []
    size = 0
    for line in lines[first : first + limit]:
        if size + len(line) > _MAX_TOOL_RESULT_CHARS:
            break
        shown.append(line)
        size += len(line)
    if not shown:
        shown = [lines[first][:_MAX_TOOL_RESULT_CHARS]]
    return "".join(shown), first + len(shown)


def _continuation_footer(body: str, offset: int, last: int, total: int) -> str:
    """Tell the model where a partial read resumes. The footer is not file content; the prompt says so."""
    separator = "" if body.endswith("\n") else "\n"
    return (
        f"{body}{separator}[lines {offset}-{last} of {total}; call read_project_file with offset={last + 1} "
        "to continue. This line is not part of the file.]"
    )


def _list_docs(docs_dir: Path | None) -> str:
    if docs_dir is None:
        return "(no framework docs available in this installation)"
    paths = sorted(p.relative_to(docs_dir).as_posix() for p in docs_dir.rglob("*.md"))
    return "\n".join(paths) if paths else "(no framework docs available)"


def _read_doc(docs_dir: Path | None, path: str) -> str:
    if docs_dir is None:
        return "No framework docs available in this installation."
    target = _safe_doc_path(docs_dir, path)
    if target is None or not target.is_file():
        return f"No such doc: {path!r}"
    return truncate_text(target.read_text(encoding="utf-8", errors="replace"), _MAX_TOOL_RESULT_CHARS)


def _read_project_file(
    root: Path, allowed_dirs: tuple[str, ...], read_paths: set[str], path: str, offset: int, limit: int
) -> str:
    if offset < 1 or limit < 1:
        return "offset and limit must be at least 1"
    try:
        target = safe_relative_target(root, path, allowed_dirs)
    except ValueError as exc:
        return str(exc)
    if not target.is_file():
        return f"No such file: {path!r}"
    try:
        lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
    except (UnicodeDecodeError, OSError) as exc:
        return f"Could not read {path!r}: {exc}"
    key = target.relative_to(root.resolve()).as_posix()
    if not lines:
        read_paths.add(key)
        return "(empty file)"
    if offset > len(lines):
        return f"(past the end: the file has {len(lines)} lines)"
    body, last = _page_lines(lines, offset, limit)
    read_paths.add(key)
    if last >= len(lines):
        return body
    return _continuation_footer(body, offset, last, len(lines))


def make_scaffold_tools(root: Path, allowed_dirs: tuple[str, ...]) -> tuple[list[BaseTool], set[str]]:
    """Read-only tools for :func:`agenerate_plan`'s exploration loop, plus the project-relative paths
    ``read_project_file`` has shown the model. ``modify`` refuses an edit to a file outside that set, so the
    model can't change a file it never looked at.
    """
    docs_dir = _framework_docs_dir()
    read_paths: set[str] = set()

    @tool
    def list_docs() -> str:
        """List framework documentation files available via read_doc (one path per line)."""
        return _list_docs(docs_dir)

    @tool
    def read_doc(path: str) -> str:
        """Read one framework documentation file's content (path from list_docs).
        Truncated (with a trailing '...') past a size cap — a '...' ending means you were not
        shown the whole file."""
        return _read_doc(docs_dir, path)

    @tool
    def read_project_file(path: str, offset: int = 1, limit: int = _READ_LINES) -> str:
        """Read an existing project file as plain text, e.g. 'agents/foo.md' (path from Existing
        project resources). Starts at line `offset` (1-based) and returns up to `limit` lines. When the
        file continues, the last line says where to resume; that line is not part of the file.
        Read a file before you edit it."""
        return _read_project_file(root, allowed_dirs, read_paths, path, offset, limit)

    return [list_docs, read_doc, read_project_file], read_paths


def list_existing_resources(root: Path, dirs: tuple[str, ...]) -> str:
    """``- dir/: path, path, ...`` lines for name-collision / reuse context.

    Paths are relative to ``dir`` and recurse into subfolders: abt treats every file under a resource dir as
    a resource regardless of nesting, so a flat listing would hide e.g. ``workflows/team/x.yaml`` from the model.
    Hidden entries, ``__pycache__`` and ``.abtignore`` matches are skipped so the listing stays what discovery sees.
    """
    lines: list[str] = []
    for d in dirs:
        dirpath = root / d
        if not dirpath.is_dir():
            continue
        files = filter_discovered_paths([p for p in dirpath.rglob("*") if p.is_file()], root)
        rels = (p.relative_to(dirpath) for p in files)
        names = sorted(
            rel.as_posix()
            for rel in rels
            if not any(part.startswith(".") or part == "__pycache__" for part in rel.parts)
        )
        if names:
            lines.append(f"- {d}/: {', '.join(names)}")
    return "\n".join(lines) if lines else "(empty project)"


def safe_relative_target(root: Path, rel_path: str, allowed_dirs: tuple[str, ...]) -> Path:
    """Resolve *rel_path* under *root*, or raise ``ValueError`` if unsafe or out of scope.

    Does not check existence — callers decide whether an existing path is a rejection
    (``abt create``) or the point (``abt modify``).
    """
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"Refusing to write unsafe path: {rel_path!r}")
    if rel.parts[0] not in allowed_dirs:
        raise ValueError(f"Refusing to write outside {allowed_dirs}: {rel_path!r}")
    target = _resolve_within(root, rel_path)
    if target is None:
        raise ValueError(f"Refusing to write outside the project: {rel_path!r}")
    return target
