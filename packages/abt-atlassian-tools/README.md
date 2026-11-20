# abt-atlassian-tools

SDK-backed Atlassian agent tools for [abt-core](https://github.com/getyourguide/abt-core): `jira_search`, `jira_view`, `confluence_search`, `confluence_view`, `jira_add_comment`, `jira_create_issue`, and `jira_edit_issue`.

**Shorthand:** `atlassian` · **Package id:** `abt-atlassian-tools`

Replaces Atlassian MCP with small `@tool` functions (zero MCP schema tokens). Uses the same `credentials.atlassian` namespace and search logic as workflow retrievers (`abt.integrations.atlassian.search`).

```bash
abt docs package atlassian --project-root .
```

Requires `abt-core[confluence,jira]` (installed automatically via `abt deps`).

## Components

| Component | Read tools | Write tools (gated) |
|-----------|------------|---------------------|
| **jira** | `jira_search`, `jira_view` | `jira_add_comment`, `jira_create_issue`, `jira_edit_issue` |
| **confluence** | `confluence_search`, `confluence_view` | — |

Jira comment bodies and issue descriptions are **wiki markup**, not Markdown or ADF — see the
[reference docs](../../docs/reference/atlassian-tools.md#jira-bodies-are-wiki-markup-not-markdown-or-adf).

## Install

```yaml
# abt_packages.yml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-atlassian-tools
```

```bash
abt deps
```

## Agent

```yaml
tools:
  - atlassian__jira_search
  - atlassian__jira_view
  - atlassian__confluence_search
  - atlassian__confluence_view
  - atlassian__jira_add_comment   # write — needs allow_writes
  - atlassian__jira_create_issue  # write — needs allow_writes
  - atlassian__jira_edit_issue    # write — needs allow_writes
```

Specs are `shorthand__tool` (double underscore). A bare tool name is rejected for package tools.

Enable the write tools with either of:

```yaml
config:
  packages:
    abt-atlassian-tools:
      allow_writes: true          # package-wide, includes confluence
```

```yaml
config:
  packages:
    abt-atlassian-tools:
      components:
        jira:
          allow_writes: true      # jira only; confluence stays read-only
```

See [docs/reference/atlassian-tools.md](../../docs/reference/atlassian-tools.md).
