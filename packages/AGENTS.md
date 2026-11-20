# packages/ — plugin package instructions

Optional abt plugin packages shipped alongside abt-core. Each package provides LangChain `@tool` functions installed via `abt_packages.yml` and `abt deps`.

Parent repo rules apply — see [`../AGENTS.md`](../AGENTS.md).

## Shared layout

Every package under `packages/` follows the same structure:

| Path | Purpose |
|------|---------|
| `tools/` | `@tool` functions, one module per tool |
| `tests/` | Pytest suite (mocked SDK/CLI; integration tests behind markers) |
| `abt_package.yaml` | Package metadata for `abt deps` |
| `pyproject.toml` | Package metadata and deps |
| `README.md` | Install and usage docs |

## Shared conventions

- Declare tools in `abt_package.yaml` and export each `@tool` from `tools/__init__.py`; abt registers only the `BaseTool` objects that module exports (see `docs/reference/packages.md`)
- Wheel config is `bypass-selection = true` (metadata only): `abt deps` reads `tools/` from the filesystem, and a shipped top-level `tools` package would collide across packages
- Keep dependencies minimal — prefer small `@tool` functions over MCP schema overhead
- Never hard-code credentials; use `credentials.*` namespaces from consumer projects
- Packages are **read-only** unless explicitly documented otherwise

## Tool design

Rules for every `@tool` a package ships (sources: Anthropic "Writing tools for agents", OpenAI function-calling guide):

- **Name** with the service as prefix, then resource and verb (`datadog_logs_search`). The model sees the bare function name, not the `pkg__tool` spec, so `query` or `help` is ambiguous next to other packages' tools.
- **Describe** purpose, when to use it and which sibling tool to use instead, what it returns, and caveats such as units, retention and defaults. Three or four sentences is the floor.
- **Parameters** are typed, use `@tool(parse_docstring=True)` with an `Args:` entry for every parameter (descriptions and enums then reach the JSON schema), use `Literal` for closed sets, and stay flat. Do not name a parameter `args`: pydantic renames it `v__args`. Strict-mode providers reject `minLength`/`maxItems`, so validate ranges in code.
- **Bound the output.** Size default limits from a measured payload, cap responses near 25k tokens (JSON is about 3 characters per token), say when more exists and how to narrow.
- **Errors steer.** Start with `[ERROR]`, then say what would work: valid values, the command's usage, or that retrying will not help.
- **Few, workflow-level tools** plus one generic escape hatch beat one tool per endpoint; stay under about 20.
- **Validate live.** Mocked tests cannot show that a provider accepts the schema or that the model picks the right tool. Run an agent against the real service with natural-language questions that name no tool.

## Packages

| Package | Tools | Extra | Notes |
|---------|-------|-------|-------|
| [`abt-git-tools/`](abt-git-tools/) | `git_clone`, `git_log`, … | — | Local git clone/search/history/write; shorthand `git` |
| [`abt-gh-tools/`](abt-gh-tools/) | `gh_run_view`, `gh_pr_list`, … | — | GitHub CLI tools; shorthand `gh`; pair with abt-git-tools |
| [`abt-databricks-tools/`](abt-databricks-tools/) | `databricks_run_get`, `databricks_run_cancel`, `databricks_genie_ask`, … | `abt-core[databricks]` | SDK-backed read/write tools; writes gated via `config.packages`, including `databricks_query_execute`; `databricks_genie_ask` uses the managed Genie One MCP server |
| [`abt-slack-tools/`](abt-slack-tools/) | `slack_search`, `slack_thread_view`, `slack_channel_history`, `slack_post_message` | `abt-core[slack]` | Read + optional write (`slack_post_message`) |
| [`abt-atlassian-tools/`](abt-atlassian-tools/) | `jira_search`, `confluence_search`, `jira_add_comment`, … | `abt-core[confluence,jira]` | Read + optional write tools |
| [`abt-datadog-tools/`](abt-datadog-tools/) | `datadog_logs_search`, `datadog_read`, `datadog_write`, … | — (requires `pup` 2.x on PATH) | Dedicated logs/metrics/monitors/traces/incidents tools + generic `pup` read/write, allowlisted via pup's own schema; shorthand `datadog`; writes gated |

Install any package via `abt_packages.yml`:

```yaml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/<package-name>
```

## Testing

Run tests for a single package from the repo root:

```bash
uv run pytest packages/abt-git-tools/tests/ -m "not integration"
uv run pytest packages/abt-gh-tools/tests/
uv run pytest packages/abt-databricks-tools/tests/
uv run pytest packages/abt-slack-tools/tests/
uv run pytest packages/abt-atlassian-tools/tests/
uv run pytest packages/abt-datadog-tools/tests/
```

Git integration tests require live `git` + `gh` CLI:

```bash
uv run pytest packages/abt-git-tools/tests/test_integration.py -m integration
```

Datadog integration tests need `pup` 2.x on PATH; the schema-only ones need nothing else, the rest also need live `DD_API_KEY`/`DD_APP_KEY`:

```bash
DD_API_KEY=... DD_APP_KEY=... uv run pytest packages/abt-datadog-tools/tests/test_integration.py -m integration
```

## abt-datadog-tools maintenance

- **Supported pup range** is set in `tools/_spec.py`. When pup ships a new minor, run the integration tests against the real binary (they fail on a read-labelled command named like a mutation) and try each curated tool once, since no unit test checks their flags against pup's real spec and review `_DENIED_DOMAINS` for new domains that touch the local machine.
- **Subprocess environment** comes from `tools/_env.py` for every pup call, schema fetches included. Blanking a variable with `""` only works if pup treats an empty value as unset. Check each new variable against the real binary (`PUP_MOCK_SERVER` fails this).
- **Never test writes against a real org.** Probe write paths with ids that cannot exist.

## Docs

| Package | Reference guide |
|---------|-------------|
| abt-slack-tools | [`docs/reference/slack-tools.md`](../docs/reference/slack-tools.md) |
| abt-atlassian-tools | [`docs/reference/atlassian-tools.md`](../docs/reference/atlassian-tools.md) |
| abt-git-tools | [`docs/reference/git-tools.md`](../docs/reference/git-tools.md) |
| abt-gh-tools | [`docs/reference/gh-tools.md`](../docs/reference/gh-tools.md) |
| abt-databricks-tools | [`docs/reference/databricks-tools.md`](../docs/reference/databricks-tools.md) |
| abt-datadog-tools | [`docs/reference/datadog-tools.md`](../docs/reference/datadog-tools.md) |
