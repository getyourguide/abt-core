"""Chat command: interactive workflow debug REPL over a single compiled manifest."""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import rich_click as click

from abt.artifacts.compile import compile_manifest
from abt.artifacts.run_config import resolve_checkpoint_spec
from abt.cli._options import (
    checkpoint_options,
    common_project_options,
    merge_cli_mock_sources,
    mock_source_option,
    mock_sources_option,
)
from abt.commands.chat.state import compile_selector_for
from abt.exceptions import AbtError
from abt.project import ProjectContext
from abt.runtime_context import safe_activate_project


@click.command(
    "chat",
    help=(
        "Interactive debug session for one workflow: compile once, then dispatch a fresh "
        "turn on every Enter. Sources are mocked by default; exposures are always skipped."
    ),
)
@click.argument("workflow")
@common_project_options
@checkpoint_options
@mock_sources_option
@mock_source_option
def _chat_cmd(
    workflow: str,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
    checkpoint_backend: str | None,
    checkpoint_thread_id: str | None,
    checkpoint_ephemeral: bool,
    mock_sources_raw: str | None,
    mock_source_pairs: tuple[str, ...],
) -> None:
    root = Path(project_root)

    # `abt dispatch`/`abt run` reach compile through `bootstrap_project`, which does this
    # (project-layout env vars, then the profile's own `env:` block) BEFORE compiling --
    # `abt chat` does the same, so `{{ env_var(...) }}` references that only the active profile's
    # `env:` block supplies (Databricks host, MonteCarlo token, etc.) resolve before compile.
    # `safe_activate_project` (not the raising `activate_project`)
    # logs at debug and continues when profiles.yaml is missing entirely, matching every
    # other project-root command and the fixture projects under `tests/fixtures` (no profiles.yaml).
    # Deliberately NOT `bootstrap_project` itself: that also writes
    # `manifest.json` to the workspace and emits CompileBanner/phase events chat has never
    # wanted (compile once, in-process, no file writes, no compile-progress noise).
    #
    # `--workspace` must be published to AGENT_WORKSPACE_DIR BEFORE `ProjectContext.from_root`
    # -- ProjectContext resolves its own `.workspace` via `resolve_agent_workspace_dir()`,
    # which reads that env var (falling back to *root* when unset), and `apply_env()` below
    # then re-publishes `ProjectContext.workspace` right back into AGENT_WORKSPACE_DIR/
    # ABT_TARGET_DIR. Setting the env var only *after* that call (or not at all) would let
    # `apply_env()` pin the wrong (project-root) value process-wide for the rest of this
    # session -- exactly what `bootstrap_project` avoids by doing this same check first.
    if workspace:
        from abt.contracts.workspace import get_agent_workspace_override

        if get_agent_workspace_override() is None:
            os.environ["AGENT_WORKSPACE_DIR"] = str(Path(workspace).resolve())

    ProjectContext.from_root(root).apply_env()
    safe_activate_project(root, profiles_dir=profiles_dir, target=target)

    # One shared decision, not a copy of it: `compile_selector_for` (state.py) is the sole
    # owner of "a declared workflow name compiles as `workflow:<name>`, an agent name passes
    # through as a bare selector". The REPL's /reload calls the very same function, so the two
    # can't drift.
    compile_selector = compile_selector_for(root, workflow)
    try:
        manifest = compile_manifest(root, compile_selector=compile_selector, use_partial_parse=True)
    except Exception as exc:  # compile failure: never enter the loop
        raise AbtError(f"compile failed: {exc}", code="E_CHAT_COMPILE") from exc

    if workflow not in manifest.workflows:
        known = ", ".join(sorted(manifest.workflows)) or "(none)"
        raise AbtError(
            f"unknown workflow {workflow!r}. Known workflows: {known}",
            code="E_UNKNOWN_WORKFLOW",
        )

    # Chat has no source-derived thread key (that's a dispatch-only concept), so
    # abt.checkpoint.thread_id.resolve_thread_id isn't the right fit here: its precedence
    # (explicit -> source_keys -> agent_name-for-memory-only) would raise CheckpointConfigError
    # on every plain `abt chat WORKFLOW` invocation with no --thread-id. Instead: use the
    # explicit --thread-id when given, otherwise mint a short id and let the REPL print it so
    # the user can pass --thread-id back in to resume (transcript A/E in the spec). This applies
    # the same way whether or not --ephemeral is set: --ephemeral changes which checkpoint
    # backend a session runs on (see checkpoint_backend below) and skips the sqlite
    # thread/workflow-mismatch guard, but it doesn't change how the thread_id itself is chosen.
    # `.strip() or ...` (not `if checkpoint_thread_id else ...`) so a whitespace-only
    # --thread-id also falls back to a generated id instead of collapsing to "".
    thread_id = (checkpoint_thread_id or "").strip() or uuid.uuid4().hex[:8]

    # Single source of truth for which checkpoint backend this session actually runs on --
    # read by both turn.py (dispatch) and the REPL banner below, so the two can never drift
    # (Fix 3's original bug was the banner reporting "sqlite"/whatever --checkpoint-backend
    # said while turn.py silently only ever ran memory or sqlite regardless).
    # Same precedence as run/dispatch (CLI > env > agent > abt.yaml); chat only differs in
    # defaulting to sqlite so a session can be resumed with --thread-id.
    resolved_backend = resolve_checkpoint_spec(
        manifest,
        workflow,
        kind="workflow",
        cli_backend=checkpoint_backend,
        ephemeral=checkpoint_ephemeral,
        default_backend="sqlite",
    ).backend

    from abt.commands.chat.sources import known_source_names
    from abt.commands.chat.state import (
        ChatSession,
        pin_chat_sqlite_path,
        resolve_or_record_workflow_for_thread,
    )
    from abt.commands.dispatch_flags import validate_mock_sources_for_agent

    # The thread/workflow sidecar table lives INSIDE the sqlite checkpoint file, so it is
    # only meaningful when this session genuinely runs on the sqlite backend. Running it for
    # `memory`/`bedrock_agentcore`/a plugin backend created and consulted a local sqlite file
    # that had nothing to do with where state actually lives. The path is resolved (and, when
    # no path is configured, chat's own default is published via
    # ABT_CHECKPOINT_SQLITE_PATH -- see pin_chat_sqlite_path) rather than hardcoding
    # root/target/checkpoint/, so the sidecar and the checkpoint backend always agree on file.
    sqlite_path: Path | None = None
    if resolved_backend == "sqlite":
        sqlite_path = pin_chat_sqlite_path(
            project_root=root,
            workspace=workspace,
            checkpoint_config=manifest.project_config.checkpoint,
        )
        try:
            resolve_or_record_workflow_for_thread(sqlite_path, thread_id, workflow)
        except ValueError as exc:
            raise AbtError(str(exc), code="E_CHAT_THREAD_MISMATCH") from exc

    # Pinned sources: seeded once from the command line and never touched again. They stay
    # in `mocks` for every turn (turn.py reads the whole dict) and land in `pinned` so the
    # typed-input router skips them -- pinning the noisy source of a 2-source workflow is
    # what lets you go back to typing bare lines at the prompt.
    # `merge_cli_mock_sources` raises click.BadParameter on malformed input (bad YAML in
    # --mock-sources, a --mock-source pair with no `=`). Re-raised as E_CLI_USAGE so chat
    # reports it the same way `abt run`/`abt dispatch` do (cli/run.py, cli/dispatch.py)
    # instead of falling through to Click's generic parameter error.
    try:
        pinned_mocks = merge_cli_mock_sources(mock_sources_raw, mock_source_pairs) or {}
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    session = ChatSession(
        workflow=workflow,
        manifest=manifest,
        thread_id=thread_id,
        project_root=root,
        target=target,
        profiles_dir=profiles_dir,
        workspace=workspace,
        checkpoint_backend=resolved_backend,
        mocks=dict(pinned_mocks),
        pinned=frozenset(pinned_mocks),
        sqlite_path=sqlite_path,
    )

    # Validate pinned names against this session's real source universe (needs a
    # ChatSession to compute known_source_names, so this can't happen any earlier) --
    # BEFORE run_repl is entered, so a typo'd --mock-source fails fast at startup with a
    # clear error rather than silently pinning nothing and only surfacing later as a
    # confusing "name the source" message on the user's first typed line (Finding 1).
    # Reuses the exact validator `/source mock` already calls (dispatch_flags.
    # validate_mock_sources_for_agent), so chat is consistent with itself and with
    # `abt dispatch`/`abt run`, which raise the same E_CLI_USAGE-shaped error for this.
    try:
        validate_mock_sources_for_agent(pinned_mocks, agent_source_names=known_source_names(session))
    except ValueError as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc

    from abt.commands.chat.session import run_repl

    exit_code = run_repl(session, backend=resolved_backend)
    sys.exit(exit_code)
