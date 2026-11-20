"""Lazy subcommand loading so ``abt --help`` does not import every command module."""

from __future__ import annotations

import importlib
from typing import Any

import rich_click as click

# (module, attribute) — each subcommand loads only when invoked.
_COMMAND_IMPORTS: dict[str, tuple[str, str]] = {
    "approvals": ("abt.cli.approvals", "_approvals_cmd"),
    "bench": ("abt.cli.bench", "_bench_cmd"),
    "chat": ("abt.cli.chat", "_chat_cmd"),
    "clean": ("abt.cli.clean", "_clean_cmd"),
    "compile": ("abt.cli.compile", "_compile"),
    "config": ("abt.cli.config", "_config_group"),
    "create": ("abt.cli.create", "_create_cmd"),
    "debug": ("abt.cli.debug", "_debug_cmd"),
    "deps": ("abt.cli.deps", "_deps_cmd"),
    "dispatch": ("abt.cli.dispatch", "_dispatch_cmd"),
    "discover": ("abt.cli.discover", "_discover_cmd"),
    "docs": ("abt.cli.docs", "_docs"),
    "doctor": ("abt.cli.doctor", "_doctor_cmd"),
    "graph": ("abt.cli.graph", "_graph_cmd"),
    "init": ("abt.cli.init", "_init_cmd"),
    "lint": ("abt.cli.lint", "_lint_cmd"),
    "list": ("abt.cli.list", "_list_cmd"),
    "modify": ("abt.cli.modify", "_modify_cmd"),
    "publish": ("abt.cli.publish", "_publish_cmd"),
    "run": ("abt.cli.run", "_run"),
    "test": ("abt.cli.test", "_test_cmd"),
    "watch": ("abt.cli.watch", "watch_group"),
}

# One-line blurbs shown in `abt --help`, kept in sync with each command's own
# `help=` string. Static so `--help` never has to import subcommand modules.
_COMMAND_HELP: dict[str, str] = {
    "approvals": "Manage out-of-band human-in-the-loop approval rows.",
    "bench": "Did your changes make a workflow better or worse? (quality + tokens)",
    "chat": "Interactive REPL to debug one workflow turn by turn.",
    "clean": "Remove workspace artifacts (target/, run_results).",
    "compile": "Parse agents, validate the DAG, write manifest.json.",
    "config": "Inspect resolved project configuration.",
    "create": "Generate agent/source/exposure files from a natural-language prompt.",
    "debug": "Preflight checks: config, profile, live LLM connection.",
    "deps": "Install packages from abt_packages.yml.",
    "dispatch": "Run a workflow, dispatching its exposures on success.",
    "discover": "Rank agents for a query.",
    "docs": "Generate or serve the project documentation site.",
    "doctor": "Check agents for common problems (no model call; --deep adds an LLM review).",
    "graph": "Render a workflow's resolved topology from workflows/*.yaml (read-only).",
    "init": "Scaffold a new abt project (or add missing files).",
    "lint": "Check agent .md and standalone-resource .yaml files for formatting consistency.",
    "list": "List agents and their tags, or their resource wiring.",
    "modify": "Change existing agent/source/exposure files from a natural-language prompt.",
    "publish": "Publish compiled manifest to configured targets.",
    "run": "Run a single agent, no dispatch/exposures.",
    "test": "Run YAML test suites (LLM-as-judge).",
    "watch": "Manage the production trigger/dispatch service.",
}


class LazyClickGroup(click.Group):
    """Load subcommands on demand; ``--help`` lists names without importing their bodies."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        return sorted(_COMMAND_IMPORTS.keys())

    def get_command(self, ctx: click.Context, name: str) -> click.Command | None:
        spec = _COMMAND_IMPORTS.get(name)
        if spec is None:
            return None
        mod_name, attr = spec
        mod = importlib.import_module(mod_name)
        cmd = getattr(mod, attr)
        if not isinstance(cmd, click.Command):
            raise TypeError(f"{mod_name}.{attr} must be a click.Command, got {type(cmd)}")
        return cmd

    def format_commands(self, ctx: click.Context, formatter: Any) -> None:
        """Avoid ``get_command`` during help (which would eager-import every module)."""
        rows = [(n, _COMMAND_HELP.get(n, "")) for n in self.list_commands(ctx)]
        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)
