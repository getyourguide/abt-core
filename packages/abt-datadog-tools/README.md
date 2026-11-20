# abt-datadog-tools

Datadog tools for abt agents, built on the [`pup`](https://docs.datadoghq.com/cli/) CLI: six
tools for everyday investigation, plus generic read and write tools for the other Datadog APIs.

**Shorthand:** `datadog` · **Package id:** `abt-datadog-tools` · **Requires:** `pup` `>=2.0.0,<3.0.0` on `PATH`

Full reference: [docs/reference/datadog-tools.md](../../docs/reference/datadog-tools.md).

## Tools

| Tool | Access | Use it to |
|------|--------|-----------|
| `datadog_logs_search` | read | read log events |
| `datadog_logs_aggregate` | read | count or aggregate logs, by field or over time |
| `datadog_metrics_query` | read | get metric timeseries, e.g. `avg:system.cpu.user{env:prod} by {host}` |
| `datadog_monitors_search` | read | find monitors by text, status or tag |
| `datadog_traces_search` | read | find APM spans, e.g. slow or failing requests |
| `datadog_incidents_list` | read | list incidents (active ones by default) |
| `datadog_read` | read | run any other read-only `pup` command (SLOs, dashboards, hosts, ...) |
| `datadog_write` | write | run a mutating `pup` command (mute, create, update, delete) |

`datadog_read` and `datadog_write` take `domain`, `command` and `arguments`, a list with one
token per flag (`--name=value`) or positional value. A wrong domain, command or flag is
rejected with the valid options, so there is no separate help tool.

## Install

```yaml
# abt_packages.yml
packages:
  - git: https://github.com/getyourguide/abt-core.git
    revision: main
    subdirectory: packages/abt-datadog-tools
```

Then run `abt deps`.

## Usage

```yaml
tools:
  - datadog__datadog_logs_search
  - datadog__datadog_read
  - datadog__datadog_write    # needs allow_writes
```

```yaml
config:
  packages:
    abt-datadog-tools:
      allow_writes: true      # or per component: components.mutations.allow_writes
```

`datadog_write` runs with `--yes`, so a call executes as soon as the model makes it. Read the
object with `datadog_read` first. Create and update commands take a JSON body from
`--file=<path>`, which needs a tool that can write that file.

## Credentials

API key and application key. The package never runs `pup auth login`.

```yaml
credentials:
  datadog:
    api_key: "{{ env_var('DD_API_KEY') }}"
    app_key: "{{ env_var('DD_APP_KEY') }}"
    site: datadoghq.com   # optional
```

Each `pup` call runs with an empty `HOME` and `DD_TOKEN_STORAGE=file`, so a cached login or
host `pup` settings cannot override these keys. A key without the right scope gets an HTTP 403.

## Safety

- Every tool refuses domains for credentials, identity, local execution and raw HTTP (`api`, `auth`, `users`, ...).
- A command is a write if `pup` says so or if its name contains `create`, `update`, `delete`, `remove`, `mute`,
  `unmute`, `restore`, `clone` or `set`. `pup` labels a few mutations read-only.
- Only long flags the command declares are accepted. `--jq` and `--output` are reserved, since `--jq` can read
  the process environment, including the API keys.
- `--file` and `--output-file` are refused on `datadog_read`. `datadog_write` accepts `--file`, so a model can
  choose any host path as a request body: grant it only to agents you trust.
- Log content is untrusted input. Do not combine `datadog_write` with prompts that follow instructions found in logs.

## Notes

- APM durations are in nanoseconds (1 s = `1000000000`).
- A log event or span is 3-5 KB, so search tools default to 5-10 results. Page with `cursor`.
- Responses over 75,000 characters are cut, with a note on how to narrow the request.
- Prefer `datadog_logs_aggregate` to fetching logs and counting them.
