# Reference

Stable lookup material: CLI flags, config keys, env vars, Jinja rules, SDK, schemas.

| Page | Contents |
|------|----------|
| [CLI](cli.md) | Everyday commands: `init`, `run`, `dispatch`, `test`, `bench`, `compile`, `chat`, `docs` |
| [CLI (advanced)](cli-advanced.md) | `create`/`modify`, `graph`, `publish`, `approvals`, `deps`, `discover`, `lint`, `config`, `debug`, `doctor`, `list`, `clean` |
| [abt watch](watch.md) | `run`, `produce`, `consume`, `list`, the health endpoint and the invoke API |
| [Performance](performance.md) | Compile cache, live compile, `--threads`, `--manifest` |
| [Configuration](configuration.md) | `abt.yaml`, `profiles.yaml`, workspace |
| [Run artifacts](run-artifacts.md) | `run_results.json` / `dag_summary.json` schema |
| [Config precedence](config-precedence.md) | Guardrails vs invocation flags |
| [Project flags](flags.md) | `flags:` block, precedence, registry |
| [Environment variables](env-vars.md) | `ABT_*`, observability, Braintrust |
| [Jinja & template variables](jinja-variables.md) | `var()`, `context.*`, `source()` |
| [Python SDK](sdk-api.md) | `AbtRunner`, results, kwargs |
| [Inline profiles](sdk-inline-profiles.md) | Programmatic profiles |
| [abt.yaml schema](project-schema.md) | Top-level keys |
| [Agent frontmatter](../build/agents.md#all-frontmatter-fields) | Every frontmatter key an agent accepts |
| [Test checks](../build/testing.md#checks) | `says`, `contains`, `json_schema` and the other check types |
| [Errors and exit codes](errors-and-exit-codes.md) | What each exit code means, and every `E_*` error code |
| [Packages](packages.md) | `abt_packages.yml`, `abt deps`, tool specs, write gating |
| Tool packages | [git](git-tools.md), [gh](gh-tools.md), [atlassian](atlassian-tools.md), [slack](slack-tools.md), [databricks](databricks-tools.md), [datadog](datadog-tools.md) |

Concepts: [Build](../build/index.md) and the [glossary](../getting-started/key-concepts.md#glossary).
