"""Parse ``skills:`` entries into local virtual paths or remote skill references."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["RemoteSkillRef", "parse_skill_entry", "skill_directory_path", "slug_from_ref"]


@dataclass(frozen=True)
class RemoteSkillRef:
    """A reference to a SKILL.md hosted in a remote repository."""

    provider: str
    repo: str
    path: str
    ref: str | None = None


def parse_skill_entry(raw: str) -> str | RemoteSkillRef:
    """Parse a single ``skills:`` list entry.

    Returns the raw string unchanged for local virtual paths, or a
    :class:`RemoteSkillRef` for remote references like
    ``github(owner/repo/path/to/SKILL.md@main)``.
    """
    stripped = raw.strip()
    paren_idx = stripped.find("(")
    if paren_idx < 1 or not stripped.endswith(")"):
        return stripped
    provider_candidate = stripped[:paren_idx]
    if not provider_candidate.isascii() or not provider_candidate.replace("_", "").isalnum():
        return stripped

    provider = provider_candidate.lower()
    inner = stripped[paren_idx + 1 : -1].strip()

    ref: str | None = None
    at_idx = inner.rfind("@")
    if at_idx > 0:
        ref = inner[at_idx + 1 :].strip() or None
        inner = inner[:at_idx].strip()

    inner = inner.strip("/")
    parts = inner.split("/")
    if len(parts) < 3:
        raise ValueError(f"Remote skill ref requires at least owner/repo/path, got: {stripped!r}")

    repo = f"{parts[0]}/{parts[1]}"
    path = "/".join(parts[2:])

    return RemoteSkillRef(provider=provider, repo=repo, path=path, ref=ref)


def skill_directory_path(ref: RemoteSkillRef) -> str:
    """Return the remote directory path containing SKILL.md (strips trailing /SKILL.md only)."""
    p = ref.path.rstrip("/")
    if p.lower().endswith("/skill.md"):
        return p[: -len("/SKILL.md")]
    if p.lower() == "skill.md":
        return ""
    return p


def slug_from_ref(ref: RemoteSkillRef) -> str:
    """Derive a unique filesystem-safe slug from a remote skill ref.

    Incorporates repo identity and ref to avoid collisions between different
    repos or branches that have skills with the same directory name.
    Format: ``<owner>--<repo>--<skill_dir_name>`` (no ref)
    Format: ``<owner>--<repo>--<skill_dir_name>--<ref>`` (with ref)
    """
    path_stem = ref.path.strip("/")
    if path_stem.lower().endswith("/skill.md"):
        path_stem = path_stem[: -len("/SKILL.md")]
    elif path_stem.lower().endswith("skill.md"):
        path_stem = path_stem[: -len("SKILL.md")].rstrip("/")

    parts = [p for p in path_stem.split("/") if p]
    skill_name = parts[-1] if parts else "skill"
    repo_slug = ref.repo.replace("/", "--")
    raw = f"{repo_slug}--{skill_name}"
    if ref.ref:
        raw = f"{raw}--{ref.ref}"
    slug = "".join(c if ((c.isascii() and c.isalnum()) or c in "_-") else "-" for c in raw)
    if not slug:
        slug = "remote-skill"
    return slug
