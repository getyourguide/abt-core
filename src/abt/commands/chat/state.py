from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from abt.artifacts import WritableManifest
from abt.checkpoint.spec import CheckpointConfig
from abt.infra.io.private_files import create_private_file


@dataclass
class ChatSession:
    workflow: str
    manifest: WritableManifest
    thread_id: str
    project_root: Path
    target: str | None = None
    profiles_dir: str | None = None
    #: ``--workspace``: base dir runtime writes under (``<workspace>/target/``). ``None``
    #: means the orchestrator's default (the project root). Threaded through to
    #: ``run_manifest_workflow`` by turn.py so ``abt chat`` honours the flag the same way
    #: ``abt dispatch`` does, and also locates the sqlite checkpoint file.
    workspace: str | None = None
    mocks: dict[str, str] = field(default_factory=dict)  # source name -> mock payload
    live: set[str] = field(default_factory=set)  # source names opted live
    #: Source names fixed for the whole session by ``--mock-source``/``--mock-sources``.
    #: They keep their payload across every turn and are never a target for typed input,
    #: which is what lets a 2-source workflow still take a bare typed line when one of the
    #: two is pinned (see ``resolve_typed_input``).
    pinned: frozenset[str] = frozenset()
    #: What the last turn was dispatched with, as ``resolve_typed_input`` returned it:
    #: ``(source_name, text)``, or ``(None, text)`` when the text was a prompt override.
    #: ``/rerun`` and empty-Enter replay this tuple so they reproduce the same routing --
    #: a plain string could not distinguish "rerun the prompt" from "rerun that source".
    last_input: tuple[str | None, str] | None = None
    checkpoint_backend: str = "sqlite"
    #: The sqlite file this session's checkpoints and thread->workflow sidecar share, or
    #: ``None`` on a non-sqlite backend. Set by ``abt.cli.chat`` so ``/new`` can record its
    #: freshly-minted thread in the same file the startup guard wrote to.
    sqlite_path: Path | None = None


def is_declared_workflow(project_root: Path, name: str) -> bool:
    """Is *name* a workflow declared under ``<project_root>/workflows/``?

    Deliberately the raw scan, not the validated IR — only answers "is this name a
    workflow?" to pick the compile selector; real validation happens inside compile itself.
    Mirrors ``abt.runner.preparation._workflow_names``'s defensive fallback: a malformed or
    missing ``workflows/`` dir shouldn't crash this check, the real compile will surface the
    real error.

    Lives here (not in ``abt.cli.chat``) so both the CLI startup path and the REPL's
    ``/reload`` (``abt.commands.chat.session``) can import it without ``abt.commands.chat``
    reaching back into ``abt.cli`` — ``abt.cli.chat`` already imports from
    ``abt.commands.chat``, so the reverse import would invert that layering.
    """
    from abt.project import ProjectContext
    from abt.workflows import discover_workflow_names

    try:
        workflows_dir = ProjectContext.from_root(project_root).workflows_dir
        return name in discover_workflow_names(workflows_dir, project_root=project_root)
    except Exception:
        return False


def compile_selector_for(project_root: Path, name: str) -> str:
    """The ``compile_selector`` to compile *name* with: ``workflow:<name>`` for a declared workflow.

    THE single place this decision is made. A declared ``workflows/*.yaml`` name goes through
    as the explicit ``workflow:`` sigil (``abt.selector.WORKFLOW_SELECTOR_PREFIX``), which
    resolves to the union of that workflow's nodes' agent closures — so ``abt chat <workflow>``
    validates only the MCP sources/credentials the workflow actually references instead of every
    source in the project, exactly like ``abt dispatch``. A name that is not a
    declared workflow falls through as a bare agent selector so the caller's own "not a
    workflow" check still raises a real error for a genuine agent name.

    Never a bare workflow name: a bare selector is always an *agent* selector, so on a name that
    is both an agent and a workflow the sigil is what makes chat compile the workflow (and keeps
    its partial-parse cache key distinct from ``abt run -s <name>``'s).

    Both callers (``abt.cli.chat``'s startup compile and the REPL's ``/reload`` in
    ``abt.commands.chat.session``) go through here rather than each recomputing the
    ternary, so the two cannot diverge.
    """
    from abt.selector import workflow_selector

    return workflow_selector(name) if is_declared_workflow(project_root, name) else name


def resolve_chat_sqlite_path(
    *, project_root: Path, workspace: str | None, checkpoint_config: CheckpointConfig | None
) -> Path:
    """Where the sqlite checkpoint file for this session actually lives.

    Mirrors :class:`abt.checkpoint.backends.sqlite.SqliteBackend`'s own resolution rather
    than hardcoding ``<project_root>/target/checkpoint/checkpoints.sqlite``: the base is the
    *workspace* dir (``--workspace``, else the project root — the same base
    ``run_results_dir_from_workspace(workspace or project_root)`` gives the orchestrator),
    and ``checkpoint.config.path`` from ``abt.yaml`` / ``ABT_CHECKPOINT_SQLITE_PATH``
    overrides the default relative location (absolute paths win outright).
    """
    from abt.checkpoint.backends.sqlite import _DEFAULT_RELATIVE_PATH
    from abt.infra.config.settings import get_settings

    base = Path(workspace).resolve() if workspace and str(workspace).strip() else Path(project_root)

    raw_path = str(get_settings().checkpoint_sqlite_path or "").strip()
    if not raw_path and checkpoint_config is not None:
        raw_path = str(checkpoint_config.config.get("path") or "").strip()

    if raw_path:
        configured = Path(raw_path)
        return configured if configured.is_absolute() else (base / configured).resolve()
    return (base / _DEFAULT_RELATIVE_PATH).resolve()


#: Chat's default checkpoint location, deliberately NOT under ``target/``: that directory is
#: wiped wholesale by ``abt clean``, which would
#: destroy a user's chat history. Only chat moves -- ``abt dispatch``
#: and ``abt run`` keep ``SqliteBackend._DEFAULT_RELATIVE_PATH`` under ``target/`` unchanged,
#: so this carries no blast radius beyond this command.
_CHAT_RELATIVE_PATH = ".abt/chat/checkpoints.sqlite"


def pin_chat_sqlite_path(
    *, project_root: Path, workspace: str | None, checkpoint_config: CheckpointConfig | None
) -> Path:
    """Resolve chat's sqlite file, publishing the default so the backend agrees.

    The thread->workflow sidecar table lives INSIDE the same sqlite file the checkpointer
    writes, so the two MUST resolve identically. Rather than keep two copies of the path
    logic in lockstep (the failure mode a plain "change chat's default" fix would have caused),
    this publishes the chosen default to ``ABT_CHECKPOINT_SQLITE_PATH`` -- which
    ``build_checkpoint_spec`` folds into ``config["path"]`` for ``SqliteBackend`` -- so both
    sides read one value.

    A path the user configured (``ABT_CHECKPOINT_SQLITE_PATH``, or ``checkpoint.config.path``
    in ``abt.yaml``) still wins and is returned untouched: publishing our own default over it
    would silently outrank their ``abt.yaml``, since ENV beats project config in
    ``build_checkpoint_spec``'s precedence.
    """
    from abt.infra.config.settings import get_settings, reset_settings

    configured = str(get_settings().checkpoint_sqlite_path or "").strip()
    if not configured and checkpoint_config is not None:
        configured = str(checkpoint_config.config.get("path") or "").strip()
    if configured:
        return resolve_chat_sqlite_path(
            project_root=project_root, workspace=workspace, checkpoint_config=checkpoint_config
        )

    base = Path(workspace).resolve() if workspace and str(workspace).strip() else Path(project_root)
    path = (base / _CHAT_RELATIVE_PATH).resolve()
    os.environ["ABT_CHECKPOINT_SQLITE_PATH"] = str(path)
    reset_settings()  # get_settings() is @cache'd; the new value is invisible without this
    return path


def resolve_or_record_workflow_for_thread(sqlite_path: Path, thread_id: str, workflow: str) -> None:
    """Look up thread_id's recorded workflow in a small sidecar table (created if absent)
    in the same sqlite file the checkpoint backend uses. First use of a thread_id records
    *workflow*; a later use with a different workflow raises ValueError naming both, before
    any turn runs — refusing rather than silently resuming mismatched history."""
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    create_private_file(sqlite_path)
    conn = sqlite3.connect(sqlite_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS abt_chat_thread_workflow (thread_id TEXT PRIMARY KEY, workflow TEXT NOT NULL)"
        )
        row = conn.execute("SELECT workflow FROM abt_chat_thread_workflow WHERE thread_id = ?", (thread_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO abt_chat_thread_workflow (thread_id, workflow) VALUES (?, ?)",
                (thread_id, workflow),
            )
            conn.commit()
            return
        if row[0] != workflow:
            raise ValueError(
                f"thread {thread_id!r} belongs to workflow {row[0]!r}, not {workflow!r}. "
                "Use a different --thread-id or resume the original workflow."
            )
    finally:
        conn.close()
