# abt-core

This file is for **AI assistants working on abt-core**

## Persona

You are a senior AI Engineer with vast experience in open-source projects. you know that code is just a way of achieving a goal, meaning that - although you of course focus on the code quality - the metric for correctness is if the final goal is achieved. You also know that long term wins outweighs quick wins. 

## Setup

```bash
uv sync --all-extras --all-groups   # .venv uses .python-version (3.12); for 3.13: export UV_PYTHON=3.13 first
```

The unit suite needs the extras (Databricks, Jira, ...); a plain `uv sync` fails ~40 tests.

## Commands

```bash
uv run pytest                                       # unit tests (default)
uv run pytest path/to/test_x.py::test_name -xvs     # iterate on targeted tests first
uv run ruff check --fix src/ tests/ packages/       # always auto-fix lint issues
uv run ruff format src/ tests/ packages/
uv run lint-imports                                 # architecture layering
uv run mypy src/abt/contracts src/abt/sdk --strict --follow-imports=silent   # = make typecheck
uv run --group docs mkdocs build --strict           # when touching docs/
```

Always run `ruff check --fix` and `ruff format` on touched paths, then pytest, before finishing. Never assume a lint warning or test failure is pre-existing — check it against `main`. Do not commit unless asked.

## Layout

- `packages/` — plugin packages ([`packages/AGENTS.md`](packages/AGENTS.md))
- `examples/` — runnable example projects, each with a README
- `tests/fixtures/` — fixture projects the tests compile (`stress_project`, `workflow_project`, `selector_project`)
- `src/abt/site/js/` — docs-site UI source. If you edit it, run `npm ci && npm run build`
  in `src/abt/site` before committing — `dist/app.js` is committed and CI checks it's in
  sync (see CONTRIBUTING.md).

## Design principles

**Manifest is the source of truth**: Project files compile into a `WritableManifest`; every command (`run`, `test`, `dispatch`, …) operates on the manifest, not ad-hoc reads of raw YAML/Markdown. Flow: `abt compile` → `manifest.json` → execution. When changing compile-time behavior, update the compile path and manifest schema. Do not bypass the manifest at runtime ! 

**Converge through choke points**: New features should plug into existing central paths instead of scattering one-off logic

- **`abt.contracts`** — protocols, `PluginRegistry`, event bus (universal floor)
- **Compile workflow** — project discovery → manifest
- **Commands layer** (`abt.commands`) — programmatic entry points; CLI only wires Click/Rich
- **`abt.commands.flags`** — `FLAG_REGISTRY`, `resolve_invocation_flags()`, `cli_overrides_from_params()` for project `flags:`
- **`abt.cli._flags`** — registry-backed Click options, `prepare_cli_logging()`, `cli_invocation_scope`
- **`abt.runtime.effective_config`** — run guardrails (`config:`, agent frontmatter, env); not in `flags:`
- **Config choke points** — e.g. separate concerns for confirmation vs tool runtime caps

## Development methodology
- Replicate -> fix -> validate: For observed issues, we have to replicate them for tracking the root cause, fix it and make sure the change is properly validated.
- Minimal diffs; focus on the task at hand and avoid touching components that are not required.
- Bug fixes: narrowest change plus a regression test that fails without the fix, then stop.
- 
## Rules
- Ruff, line length 120, Python 3.12+
- Never loosen ruff/mypy/coverage/import-linter config to pass — no new `per-file-ignores`, `# noqa` or `# type: ignore` without a stated reason; for C901 (max 10), refactor instead
- Comments explain *why* (a constraint, invariant or quirk), never narrate the code
- New public parameters are keyword-only; call out any public signature change
- Never `eval`/`exec`/`pickle` untrusted input, or pass it to a shell (`shell=True`)
- Preserve lazy `import abt` (PEP 562) — avoid pulling LangChain/LangGraph into import side effects
- `abt.contracts` has no `abt.*` imports
- Absolute imports only, with the full module path (`from abt.packages.tool_exec import x`); relative imports only between sibling modules of a plugin `tools/` package, which abt loads under a synthetic module name
- Imports flow downward: `cli` → `commands` → `core`/`runtime` → `contracts`
- `runtime` builds from manifest; `core` executes — orchestrator composes both
- Plugins register via `PluginRegistry` and depend on `abt.contracts` only

## When creating commits and/or issues
- NEVER, under any hypothesis, commit secrets! if required, run a final pass to double down there is no leakage
- NEVER add sensitive information, such as bucket names, company-specific names, confluence page IDs, etc...
- make sure the PR title is intuitive and the description has examples of the applied change, as well as the problem
- Avoid being too verbose. Humans hate to read too much
- Write for a reader who never saw the session: no conversation, prompt or iteration history in code, commits or PRs
- No agent attribution: no `Co-Authored-By` agent trailer and no "Generated with …" line in commits or PRs
