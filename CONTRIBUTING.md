# Contributing to abt-core

Thank you for your interest in contributing to abt-core! This document provides
guidelines and information for contributors.

## Reporting Bugs

Open an issue with the [bug report template](.github/ISSUE_TEMPLATE/bug_report.md). Include the `abt` command you ran, what you expected, the output of `abt --version`, and your Python version and OS. Run the command with `--debug` and attach the relevant lines of `logs/abt.log`, with credentials removed. For a feature idea, use the [feature request template](.github/ISSUE_TEMPLATE/feature_request.md). Report security problems privately, as described in [SECURITY.md](SECURITY.md).

## Development Setup

Requires Python 3.12+ (CI runs 3.12 and 3.13) and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/getyourguide/abt-core.git
cd abt-core

# Create .venv and install every extra and dependency group (dev, docs, ...)
uv sync --all-extras --all-groups
```

`uv sync` uses the interpreter pinned in `.python-version` (3.12). To work on 3.13, export
`UV_PYTHON=3.13` before the first `uv sync` and keep it set: a one-off `uv sync --python 3.13` is
undone by the next plain `uv run`, which recreates the 3.12 environment.

The unit suite needs the extras: without them the Databricks and Jira tests fail (about 40 tests
after a plain `uv sync`). CI installs them too. `make sync`, `make lint`, `make typecheck` and
`make test` wrap these commands.

Run the same checks CI runs before opening a PR:

```bash
uv run ruff check --fix src/ tests/ packages/
uv run ruff format src/ tests/ packages/
uv run lint-imports                                                    # architecture layering
uv run mypy src/abt/contracts src/abt/sdk --strict --follow-imports=silent   # `make typecheck`
uv run pytest                                                          # unit tests (docs-UI tests skip until `npm ci` in src/abt/site)
for pkg in packages/*/; do uv run pytest "${pkg}tests/" -m "not external_live" -o addopts=; done   # plugin package suites, as CI runs them
uv run --group docs mkdocs build --strict                              # when you touch docs/
```

The unit suite needs no credentials and no `profiles.yaml`. The docs-UI tests need Node.js and the
jsdom dev dependency, and skip with a reason until you install it:

```bash
(cd src/abt/site && npm ci)
```

See the [contributing guide](docs/project/contributing.md) for running abt locally.

### Docs-site UI

`src/abt/site` is a small Vite-bundled JS app (source under `src/abt/site/js/`) that
`abt docs generate`/`abt docs serve` embed as the agent-catalog UI. The built bundle,
`src/abt/site/dist/app.js`, is committed to git so a plain `pip install` never needs Node. The UI tests do need Node, and so does any edit under `src/abt/site/js/`, which must be rebuilt:

```bash
cd src/abt/site
npm ci
npm run build
```

CI (`.github/workflows/docs-ui.yml`) fails the PR if `dist/app.js` doesn't match a
fresh build of `js/*.js`, so don't skip this step.

## Running Tests

```bash
# Unit tests (default)
uv run pytest

# With coverage
uv run pytest --cov

# Integration tests (skipped unless the env var is set). The fixture projects read git-ignored
# profiles.yaml files and two MCP tokens. CI stubs them with `cp -f`; `cp -n` keeps a profiles.yaml you
# already have, so your own model settings and credentials are never overwritten. To reproduce CI
# exactly, move yours aside and use `cp -f`:
cp -n tests/fixtures/stress_project/profiles.yaml.example tests/fixtures/stress_project/profiles.yaml
export GITHUB_MCP_TOKEN=dummy MONTECARLO_MCP_TOKEN=dummy
ABT_INTEGRATION_TESTS=1 uv run pytest -m integration

# Performance benchmarks (the perf marker is deselected by default addopts)
uv run pytest tests/perf/ -m perf
```

## Pull Requests

- Branch from `main` and keep each PR to one change.
- Use a conventional title, such as `fix(git-tools): reject dash-prefixed clone repo`.
- In the description, say what was wrong, what changed, and show a before and after
  example. Reviewers should not need the session that produced the change.
- Add a regression test for every bug fix.
- CI runs on every PR, including forks, on GitHub-hosted runners. A maintainer approves the first run
  from a new contributor (see [SECURITY.md](SECURITY.md#pull-requests-from-forks)). Run the checks above
  locally first.
- By participating, you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).

## Code Style

- We use [Ruff](https://docs.astral.sh/ruff/) for linting and formatting.
- Line length: 120 characters.
- Target Python version: 3.12+.
- Run `uv run ruff check --fix src/ tests/ packages/` to auto-fix issues.
- Run `uv run ruff format src/ tests/ packages/` to format code.

## Stability Policy

abt-core is pre-1.0 (see `classifiers` in `pyproject.toml`: "Development Status
:: 3 - Alpha"). Breaking changes — renamed commands, flags, config keys, or
Python APIs — land on minor version bumps as direct replacements. Check the GitHub release notes before upgrading across a minor version.

## Architecture Guidelines

- **`abt.contracts`** is the universal dependency floor. It must have zero
  `abt.*` imports (only stdlib + pydantic + msgspec).
- **Import direction is downward only**: `cli` -> `commands` -> `core`/`runtime`
  -> `contracts`. Never import upward.
- **Manifest is the sole execution input.** Every command operates on a
  `WritableManifest`, not raw project files.
- **One registry pattern** (`PluginRegistry`) for all extension discovery.

### Choke-point map (where new behavior should land)

| Concern | Module | Notes |
|---------|--------|-------|
| User-facing CLI output | `abt.cli._ui` | `info` / `warn` / `error` / `plain` — not raw `click.echo` |
| Dispatch-only flags | `abt.commands.dispatch_flags` | `parse_mock_sources`, `parse_mock_sources_dict`, `validate_mock_sources_for_agent`; parity with Click + runner |
| Guardrail resolution | `abt.runtime.effective_config` | Config-only; `GuardrailContext` for dispatch scope |
| Dry-run plans | `abt.commands.dry_run` | Typed `DryRunPlan` for `run` and `test` |
| Workflow execution | `abt.commands.dispatch_run.coordinator` | `run_manifest_workflow`; phase events, run_id propagation |
| Observability | `abt.infra.observability.hooks` | Compile, stream, EventBus only |
| Typed errors | `abt.exceptions` | Stable `E_*` codes at CLI boundaries |
| Project `flags:` and CLI flag options | `abt.commands.flags.FLAG_REGISTRY`, `abt.cli._flags` | One `FlagSpec` per flag; see below |

### Adding a project flag or CLI flag

A flag that can be set in `abt.yaml` under `flags:`, in an environment variable and on the command line goes
through one registry, so the three agree on precedence (CLI, then env, then `abt.yaml`, then default):

1. Add a `FlagSpec` to `FLAG_REGISTRY` in `src/abt/commands/flags.py`: its `name`, value `type`, `default`,
   `env_var`, `cli_flag`/`cli_kwarg` and the `commands` it applies to. `project_only=True` makes it an `abt.yaml`
   flag with no CLI option.
2. Add the field, with the same name, to `ProjectFlags` and `InvocationFlags` in `src/abt/contracts/flags.py`.
3. For a CLI option, add a branch for the flag to `flags_click_options_for` in `src/abt/cli/_flags.py`, with its
   help text. Add the option as a parameter of each command callback in `src/abt/cli/` named in the spec's
   `commands` (the decorator attaches it only to those), and pass it to `build_cli_flag_overrides` for CLI
   logging and reporting. Commands that use `cli_invocation_scope` hand the result to that scope. Runner-backed
   commands (`run`, `test`, `dispatch`) take the option as an individual keyword instead: add it to
   `RunnerInvokeOptions` and `OPTION_SPECS` in `src/abt/runner/`, and pass the callback value to
   `invoke_runner_for_cli`. The runner builds the overrides and binds the scope. Read the resolved value from the
   scope, never from raw `abt.yaml`.
4. Add the flag to the table in [Project flags reference](docs/reference/flags.md).

See [Retry layering](docs/guides/retries.md) and
[Config precedence](docs/reference/config-precedence.md).
