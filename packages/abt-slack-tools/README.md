# abt-slack-tools

SDK-backed Slack agent tools for [abt-core](https://github.com/getyourguide/abt-core): `slack_search`, `slack_thread_view`, `slack_channel_history` and `slack_post_message`.

**Shorthand:** `slack` · **Package id:** `abt-slack-tools`

Uses `credentials.slack.bot_token` (plus an optional `user_token` for workspace-wide search) and [`abt.integrations.slack`](../../src/abt/integrations/slack/).

```bash
abt docs package slack --project-root .
```

Requires `abt-core[slack]` (installs `slack_sdk` from [pyproject.toml](../../pyproject.toml) optional extra).

## Components

| Component | Read tools | Write tools (gated) |
|-----------|------------|---------------------|
| **search** | `slack_search` | — |
| **threads** | `slack_thread_view` | — |
| **history** | `slack_channel_history` | — |
| **messaging** | — | `slack_post_message` |

## Install

```yaml
# abt_packages.yml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-slack-tools
```

```bash
abt deps
```

## Agent

```yaml
tools:
  - slack__slack_search
  - slack__slack_thread_view
  - slack__slack_channel_history
  - slack__slack_post_message   # write — needs allow_writes
```

See [docs/reference/slack-tools.md](../../docs/reference/slack-tools.md).
