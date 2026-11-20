"""``ProjectContext``: resolved on-disk layout (``paths:`` in ``abt.yaml``) for one project root."""

from __future__ import annotations

import os
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from abt.exceptions import ProjectConfigError
from abt.project.yaml_io import _load_abt_yaml, _merge_dict

_active_project_ctx: ContextVar[ProjectContext | None] = ContextVar("abt_active_project_ctx", default=None)


def active_project_context() -> ProjectContext | None:
    """The single in-process accessor for project paths.

    The :class:`ProjectContext` bound by the latest :meth:`ProjectContext.apply_env` in this
    context; else one rebuilt from ``ABT_PROJECT_ROOT`` (a bind made inside a copied context —
    e.g. a compile phase on a worker thread — does not flow back to the caller). The other
    ``ABT_*_DIR`` env vars are published for user tool code / subprocesses only; abt never
    reads them back.
    """
    ctx = _active_project_ctx.get()
    if ctx is not None:
        return ctx
    raw = os.environ.get("ABT_PROJECT_ROOT", "").strip()
    return ProjectContext.from_root(Path(raw)) if raw else None


#: Default ``paths.skills``: abt's own namespace, so agent skills don't mix with the
#: ``.agents/skills/`` that coding assistants (Codex, Cursor, …) read for themselves.
DEFAULT_SKILLS_DIR = ".abt/skills"

#: ``paths:`` keys read as a single path string with no fallback for a bad value. ``mcps`` and
#: ``skills`` are left out on purpose: they fall back to their defaults (``skills`` also takes a list).
_PATH_KEYS_WITHOUT_FALLBACK = (
    "agents",
    "contracts",
    "exposures",
    "external",
    "few_shots",
    "handlers",
    "macros",
    "prompts",
    "providers",
    "retrievers",
    "sources",
    "tests",
    "tools",
    "transformers",
    "triggers",
    "workflows",
)


@dataclass(frozen=True)
class ProjectContext:
    project_root: Path
    workspace: Path
    logs_dir: Path
    run_results_dir: Path
    agents_dir: Path
    few_shots_dir: Path
    tools_dir: Path
    mcps_dir: Path
    skills_dirs: list[Path]
    external_dir: Path
    tests_dir: Path
    prompts_dir: Path
    sources_dir: Path
    exposures_dir: Path
    retrievers_dir: Path
    transformers_dir: Path
    triggers_dir: Path
    providers_dir: Path
    contracts_dir: Path
    handlers_dir: Path
    workflows_dir: Path
    macros_dirs: list[Path]

    def validate_mcps_path(self) -> None:
        """Raise if ``paths.mcps`` resolves to a non-directory path that exists (e.g. a file)."""
        p = self.mcps_dir
        if p.exists() and not p.is_dir():
            raise ProjectConfigError(
                f"MCP sources path must be a directory, not a file: {p}. Check paths.mcps in abt.yaml.",
                code="E_INVALID_MCPS_PATH",
            )

    @classmethod
    def from_root(cls, root: Path, *, overrides: dict | None = None) -> ProjectContext:
        # ``.absolute()`` keeps a symlinked root logical (git-sync rotation safe); subdir
        # paths below use ``.absolute()`` for the same reason — see abt.runtime_context.
        root = root.absolute()
        cfg = _load_abt_yaml(root)
        if overrides:
            cfg = _merge_dict(cfg, overrides)
        paths = cfg.get("paths", {}) if isinstance(cfg.get("paths"), dict) else {}
        # A bad value for a key abt reads would otherwise raise a raw TypeError from ``root / value``
        # (or resolve to the project root for ""). Keys abt does not read stay ignored, as documented.
        # ``mcps`` and ``skills`` keep their own fallbacks.
        for key in _PATH_KEYS_WITHOUT_FALLBACK:
            if key in paths:
                value = paths[key]
                if not isinstance(value, str) or not value.strip():
                    raise ProjectConfigError(
                        f"paths.{key} must be a non-empty path string (got {value!r}) in abt.yaml.",
                        code="E_INVALID_ABT_YAML",
                    )

        agents_rel = paths.get("agents", "agents")
        few_shots_rel = paths.get("few_shots", "few_shots")
        tools_rel = paths.get("tools", "tools")
        mcps_rel = paths.get("mcps", "mcps")
        if not isinstance(mcps_rel, str):
            mcps_rel = "mcps"
        external_rel = paths.get("external", "external")
        tests_rel = paths.get("tests", "tests")
        prompts_rel = paths.get("prompts", "prompts")
        sources_rel = paths.get("sources", "sources")
        exposures_rel = paths.get("exposures", "exposures")
        retrievers_rel = paths.get("retrievers", "retrievers")
        transformers_rel = paths.get("transformers", "transformers")
        triggers_rel = paths.get("triggers", "triggers")
        providers_rel = paths.get("providers", "providers")
        contracts_rel = paths.get("contracts", "contracts")
        handlers_rel = paths.get("handlers", "handlers")
        workflows_rel = paths.get("workflows", "workflows")
        macros_rel = paths.get("macros", "macros")

        skills_raw = paths.get("skills")
        if isinstance(skills_raw, str):
            skills_raw = [skills_raw]
        if not isinstance(skills_raw, list):
            skills_raw = [DEFAULT_SKILLS_DIR]
        if not all(isinstance(s, str) for s in skills_raw):
            raise ProjectConfigError(
                f"paths.skills entries must all be strings (got {skills_raw!r}) in abt.yaml.",
                code="E_INVALID_SKILLS_PATH",
            )
        from abt.contracts.workspace import resolve_agent_workspace_dir

        workspace = resolve_agent_workspace_dir(project_root=root)

        from abt.packages.discovery import package_macro_directories

        macro_candidates = [(root / macros_rel).absolute(), *package_macro_directories(root)]
        macros_dirs = [p for p in macro_candidates if p.is_dir()]

        return cls(
            project_root=root,
            workspace=workspace,
            logs_dir=(workspace / "logs").absolute(),
            run_results_dir=(workspace / "target" / "run_results").absolute(),
            agents_dir=(root / agents_rel).absolute(),
            few_shots_dir=(root / few_shots_rel).absolute(),
            tools_dir=(root / tools_rel).absolute(),
            mcps_dir=(root / mcps_rel).absolute(),
            skills_dirs=[(root / s).absolute() for s in skills_raw],
            external_dir=(root / external_rel).absolute(),
            tests_dir=(root / tests_rel).absolute(),
            prompts_dir=(root / prompts_rel).absolute(),
            sources_dir=(root / sources_rel).absolute(),
            exposures_dir=(root / exposures_rel).absolute(),
            retrievers_dir=(root / retrievers_rel).absolute(),
            transformers_dir=(root / transformers_rel).absolute(),
            triggers_dir=(root / triggers_rel).absolute(),
            providers_dir=(root / providers_rel).absolute(),
            contracts_dir=(root / contracts_rel).absolute(),
            handlers_dir=(root / handlers_rel).absolute(),
            workflows_dir=(root / workflows_rel).absolute(),
            macros_dirs=macros_dirs,
        )

    def apply_env(self) -> None:
        """Bind this context as :func:`active_project_context` and publish its paths as env vars
        (documented for user tool code / subprocesses — abt reads the contextvar).

        Mutates :data:`os.environ` process-wide (including ``ABT_PROJECT_ROOT`` and
        other ``ABT_*`` layout variables). For programmatic multi-project use where
        you want to avoid publishing *profile* ``env:`` entries but still accept
        core path variables, prefer :func:`abt.runtime_context.activate_project`
        with ``publish_profile_env=False`` and read paths from
        :class:`ProjectContext` instead of re-resolving them from env.

        To avoid process-wide environment writes entirely (e.g. multiple isolated
        projects in one process), construct and pass a :class:`ProjectContext`
        instance directly and do not call :meth:`apply_env` (or helpers that call
        it).
        """
        _active_project_ctx.set(self)
        os.environ["ABT_PROJECT_ROOT"] = str(self.project_root)
        os.environ["ABT_AGENTS_DIR"] = str(self.agents_dir)
        os.environ["ABT_FEW_SHOTS_DIR"] = str(self.few_shots_dir)
        os.environ["ABT_TOOLS_DIR"] = str(self.tools_dir)
        os.environ["ABT_CONTRACTS_DIR"] = str(self.contracts_dir)
        os.environ["ABT_MCPS_DIR"] = str(self.mcps_dir)
        os.environ["ABT_EXTERNAL_DIR"] = str(self.external_dir)
        os.environ["ABT_SKILLS_DIRS"] = ":".join(str(p) for p in self.skills_dirs)
        os.environ["ABT_PROMPTS_DIR"] = str(self.prompts_dir)
        os.environ["ABT_SOURCES_DIR"] = str(self.sources_dir)
        os.environ["ABT_EXPOSURES_DIR"] = str(self.exposures_dir)
        os.environ["ABT_RETRIEVERS_DIR"] = str(self.retrievers_dir)
        os.environ["ABT_TRANSFORMERS_DIR"] = str(self.transformers_dir)
        os.environ["ABT_TRIGGERS_DIR"] = str(self.triggers_dir)
        os.environ["ABT_PROVIDERS_DIR"] = str(self.providers_dir)
        os.environ["ABT_HANDLERS_DIR"] = str(self.handlers_dir)
        os.environ["ABT_WORKFLOWS_DIR"] = str(self.workflows_dir)
        os.environ["ABT_MACROS_DIRS"] = ":".join(str(p) for p in self.macros_dirs)
        from abt.contracts.workspace import get_agent_workspace_override

        if get_agent_workspace_override() is None:
            os.environ["AGENT_WORKSPACE_DIR"] = str(self.workspace)
            os.environ["ABT_TARGET_DIR"] = str((self.workspace / "target").absolute())
