# abt-databricks-tools

SDK-backed Databricks agent tools (`databricks-sdk` / `abt-core[databricks]`).

**Shorthand:** `databricks` · **Package id:** `abt-databricks-tools`

Tool names carry the `databricks_` prefix (the model sees the bare name). List individual tools in agents.

```bash
abt docs package databricks --project-root .   # full component → tool catalog
```

## Components

| Component | Read tools | Write tools (gated) |
|-----------|------------|---------------------|
| **jobs** | `databricks_job_get`, `databricks_job_runs_list`, `databricks_run_get`, `databricks_run_output_get` | `databricks_run_cancel`, `databricks_job_run_now` |
| **pipelines** | `databricks_pipeline_events_list` | — |
| **sql** | `databricks_warehouse_list`, `databricks_warehouse_get`, `databricks_query_history_list`, `databricks_query_get` | — |
| **statements** | — | `databricks_query_execute` (runs any SQL the credential allows) |
| **compute** | `databricks_cluster_get` | `databricks_cluster_start`, `databricks_cluster_terminate` |
| **notebooks** | `databricks_notebook_list`, `databricks_notebook_get` | — |
| **admin** | `databricks_permissions_get` | — |
| **genie** | `databricks_genie_ask` | — |

## Tool spec syntax

```yaml
tools:
  - databricks__databricks_run_get
  - databricks__databricks_run_cancel      # write — needs allow_writes
```

**Wildcards:** `databricks__*` expands to all enabled tools; write tools are included only when `allow_writes` permits.

**Not allowed (compile error):** unknown specs like `databricks__jobs`, `databricks__write` — those tools do not exist in the manifest.

Write tools require `config.packages.abt-databricks-tools.allow_writes: true` or per-component override:

```yaml
config:
  packages:
    abt-databricks-tools:
      allow_writes: false
      components:
        jobs:
          allow_writes: true        # only jobs writes; compute stays read-only
        statements:
          allow_writes: true        # enables databricks_query_execute
```

## Installation

```yaml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-databricks-tools
```

```bash
abt deps
```

## Credentials

```yaml
credentials:
  databricks:
    host: https://your-workspace.cloud.databricks.com
    token: "{{ env_var('DATABRICKS_TOKEN') }}"
```

## Genie One (`databricks_genie_ask`)

`databricks_genie_ask` talks to Genie One through the **Genie MCP server on Unity AI Gateway**
(`https://<host>/ai-gateway/mcp-services/system.ai.genie_one_mcp?o=<workspace-id>`) with the same
`credentials.databricks` entry — a PAT works. Set `ABT_DATABRICKS_GENIE_MCP_URL` to use another endpoint. One call does ask → poll → result and returns Genie's answer,
cited sources, an *Explore in Databricks* link and the `conversation_id` for follow-ups.

Requirements:

- Workspace preview **Managed MCP Servers** enabled (admin: username → Previews).
- The credential needs `EXECUTE` on `system.ai.genie_one_mcp`, plus the `ai-gateway` OAuth scope when using OAuth.

Timeout: default 300 s; override per call with `poll_timeout_seconds`, or per deployment with the
`DATABRICKS_GENIE_ASK_REQUEST_TIMEOUT` env var — e.g. in `profiles.yaml` → `outputs.<target>.env`. Single-space Genie servers
(`/api/2.0/mcp/genie/{space_id}`) expose differently named tools and are not covered.

See [databricks-tools](../../docs/reference/databricks-tools.md) for full documentation.
