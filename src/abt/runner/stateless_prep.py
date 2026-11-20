"""Bootstrap helpers for stateless run/dispatch preparation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from abt.bootstrap import BootstrapState, bootstrap_project
from abt.commands.stateless_guard import assert_stateless_compatible_dispatch

if TYPE_CHECKING:
    from abt.artifacts.run_config import EntryKind
    from abt.runner.cli_args import RunnerInvokeOptions


@contextmanager
def _bootstrap_for_opts(
    opts: RunnerInvokeOptions,
    *,
    manifest_override: Any,
    compile_selector: str | None,
    compile_prompt_stem: str | None = None,
    stateless_entry: tuple[EntryKind, str] | None = None,
    write_manifest_artifact: bool = True,
    execute: bool = False,
) -> Iterator[BootstrapState]:
    from abt.commands.flags import effective_live_compile

    with bootstrap_project(
        project_root=opts.project_root,
        workspace=opts.workspace,
        target=opts.target,
        profiles_dir=opts.profiles_dir,
        cli_template_vars=opts.cli_vars,
        compile_selector=compile_selector,
        compile_prompt_stem=compile_prompt_stem,
        manifest_override=manifest_override,
        lazy_context=opts.lazy,
        publish_profile_env=opts.publish_profile_env,
        profile=opts.profile,
        dry_run=opts.dry_run,
        execute=execute,
        checkpoint_backend=opts.checkpoint_backend,
        checkpoint_thread_id=opts.checkpoint_thread_id,
        checkpoint_ephemeral=opts.checkpoint_ephemeral,
        # ``no_partial_parse`` resolves inside bootstrap via the invocation-flags
        # scope; ``live`` does not, so resolve it here (CLI parity). Pass
        # ``None`` (not a literal bool) so this reads whatever ``--live``/``--no-live``
        # (or project/env default) already resolved into the active invocation-flags scope,
        # instead of overriding it.
        live=effective_live_compile(None),
        stateless=opts.stateless,
        write_manifest_artifact=write_manifest_artifact,
    ) as bootstrap:
        if opts.stateless and stateless_entry is not None:
            kind, name = stateless_entry
            assert_stateless_compatible_dispatch(
                bootstrap.manifest,
                name,
                bootstrap.root,
                kind=kind,
                workspace=opts.workspace,
                checkpoint_backend=opts.checkpoint_backend,
                checkpoint_ephemeral=opts.checkpoint_ephemeral,
            )
        yield bootstrap
