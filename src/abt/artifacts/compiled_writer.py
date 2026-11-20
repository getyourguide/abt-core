"""Materialise compiled agent and prompt bodies under ``target/compiled/<project>/``.

Mirrors dbt-core's ``target/compiled/<project_name>/...`` layout: paths follow each
resource's ``source_path`` relative to the project root.
"""

from __future__ import annotations

from pathlib import Path

from abt.artifacts.models import AgentResource, WritableManifest
from abt.infra.io.atomic_write import atomic_dir
from abt.infra.io.private_files import PRIVATE_DIR_MODE, write_private_text
from abt.log import get_logger

logger = get_logger(__name__)


def _compiled_root_for_project(workspace: Path, project_name: str) -> Path:
    """Return resolved ``<workspace>/target/compiled/<project>/`` constrained under the compiled base.

    Rejects path separators, ``..``, absolute paths, and NUL so ``shutil.rmtree`` cannot target
    directories outside ``target/compiled/``.
    """
    if "\x00" in project_name:
        msg = f"Invalid project_name (NUL): {project_name!r}"
        raise ValueError(msg)
    segment = project_name.strip()
    if not segment:
        msg = "Invalid project_name: empty"
        raise ValueError(msg)
    rel = Path(segment)
    if rel.is_absolute():
        msg = f"Invalid project_name (absolute path): {project_name!r}"
        raise ValueError(msg)
    parts = rel.parts
    if len(parts) != 1:
        msg = f"Invalid project_name (must be a single directory name, got {len(parts)} segments): {project_name!r}"
        raise ValueError(msg)
    name = parts[0]
    if name in (".", ".."):
        msg = f"Invalid project_name: {project_name!r}"
        raise ValueError(msg)
    compiled_base = (workspace / "target" / "compiled").resolve()
    root = (compiled_base / name).resolve()
    try:
        root.relative_to(compiled_base)
    except ValueError as exc:
        msg = f"Invalid project_name {project_name!r}: escapes compiled output directory"
        raise ValueError(msg) from exc
    return root


def _dest_under_compiled_root(root: Path, source_path: str) -> Path:
    """Resolve ``root / source_path`` and ensure it stays under *root*."""
    if "\x00" in source_path:
        msg = f"Invalid source_path (NUL): {source_path!r}"
        raise ValueError(msg)
    rel = Path(source_path)
    if rel.is_absolute():
        msg = f"Invalid source_path (absolute): {source_path!r}"
        raise ValueError(msg)
    if ".." in rel.parts:
        msg = f"Invalid source_path (contains ..): {source_path!r}"
        raise ValueError(msg)
    root_res = root.resolve()
    dest = (root_res / rel).resolve()
    try:
        dest.relative_to(root_res)
    except ValueError as exc:
        msg = f"Invalid source_path {source_path!r}: escapes compiled output directory"
        raise ValueError(msg) from exc
    return dest


def _prompt_as_run(agent: AgentResource) -> str:
    """The prompt variant ``abt run <agent>`` sends: file pointers only when the agent runs with file tools.

    Mirrors ``select_system_prompt`` as the supervisor build calls it, so ``target/compiled`` shows what the model reads.
    """
    from abt.runtime.agent_build.feature_settings import supervisor_has_file_tools

    if agent.source_path.endswith(".py") or supervisor_has_file_tools(agent, has_subagents=bool(agent.activates)):
        return agent.runtime_system_prompt
    return agent.runtime_system_prompt_no_file_tools or agent.runtime_system_prompt


def write_compiled_files(manifest: WritableManifest, workspace: Path) -> dict[str, int]:
    """Write compiled artifacts to ``<workspace>/target/compiled/<project_name>/``.

    Returns counts ``{"agents": n, "prompts": n}`` matching files written. The output
    directory is built beside the target and swapped in whole, replacing the previous one
    (idempotent compile): concurrent compiles never delete each other's files mid-write, and a
    failed compile leaves the previous output in place.
    """
    root = _compiled_root_for_project(workspace, manifest.metadata.project_name)
    counts = {"agents": 0, "prompts": 0}

    with atomic_dir(root, mode=PRIVATE_DIR_MODE) as staging:
        for agent in manifest.agents.values():
            if not agent.is_runnable:
                # Not compiled by this invocation (selective `-s` compile) — writing it would
                # emit a zero-byte file while the reported count claimed a full project.
                continue
            out = _dest_under_compiled_root(staging, agent.source_path)
            out.parent.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
            write_private_text(out, _prompt_as_run(agent))
            counts["agents"] += 1

        for prompt in manifest.prompts.values():
            out = _dest_under_compiled_root(staging, prompt.source_path)
            out.parent.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
            write_private_text(out, prompt.compiled_content)
            counts["prompts"] += 1

    logger.info(
        "[COMPILE] Wrote compiled files under %s (agents=%d prompts=%d)",
        root,
        counts["agents"],
        counts["prompts"],
    )
    return counts
