"""CompositeBackend that narrows skill discovery to the configured allowlist."""

from __future__ import annotations

from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import BackendProtocol, LsResult

from abt.skills.paths import filter_skill_dir_paths_by_allowlist, normalize_skill_source_virtual


class SkillFilteringCompositeBackend(CompositeBackend):
    """``CompositeBackend`` whose ``ls``/``als`` hide skill dirs outside *skill_allowmap*.

    A subclass, never a wrapper: deepagents picks the agent's state schema (and other
    capabilities) by ``isinstance``/class-attribute probes on the backend, which a
    delegating proxy defeats.
    """

    def __init__(
        self,
        default: BackendProtocol,
        routes: dict[str, BackendProtocol],
        *,
        artifacts_root: str = "/",
        skill_allowmap: dict[str, frozenset[str]] | None = None,
    ) -> None:
        super().__init__(default, routes, artifacts_root=artifacts_root)
        self.skill_allowmap = (
            {normalize_skill_source_virtual(k): v for k, v in skill_allowmap.items()} if skill_allowmap else None
        )

    def _filter(self, path: str, result: LsResult) -> LsResult:
        if not self.skill_allowmap or result.error or not result.entries:
            return result
        skill_dirs = [e["path"] for e in result.entries if e.get("is_dir")]
        allowed = set(filter_skill_dir_paths_by_allowlist(path, skill_dirs, self.skill_allowmap))
        if len(allowed) == len(skill_dirs):
            return result
        return LsResult(entries=[e for e in result.entries if not e.get("is_dir") or e["path"] in allowed])

    def ls(self, path: str) -> LsResult:
        return self._filter(path, super().ls(path))

    async def als(self, path: str) -> LsResult:
        return self._filter(path, await super().als(path))
