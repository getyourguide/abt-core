<p align="center">
  <img src="https://raw.githubusercontent.com/getyourguide/abt-core/main/docs/images/logo.png" width="175" alt="Agent Build Tool" />
</p>

<h1 align="center">abt</h1>
<p align="center"><strong>Write AI agents as files. Test them like code.<br />Run them where your team already works.</strong></p>

<p align="center">
<code>abt</code> (Agent Build Tool) checks your agents' wiring before anything runs, tests and benchmarks every change, and runs them on real events at scale.
</p>

<p align="center">
  <a href="https://github.com/getyourguide/abt-core/blob/main/docs/getting-started/quickstart.md">Quickstart</a> ·
  <a href="https://github.com/getyourguide/abt-core/blob/main/docs/index.md">Docs</a> ·
  <a href="https://github.com/getyourguide/abt-core/tree/main/examples">Examples</a> ·
  <a href="#contributing">Contributing</a>
</p>

<p align="center">
  <a href="https://github.com/getyourguide/abt-core/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-blue.svg" alt="License"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python"></a>
  <a href="https://github.com/getyourguide/abt-core/blob/main/docs/index.md"><img src="https://img.shields.io/badge/docs-MkDocs-526CFE?logo=materialformkdocs&logoColor=white" alt="Docs"></a>
  <img src="https://img.shields.io/badge/status-alpha-orange" alt="Alpha">
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/getyourguide/abt-core/main/assets/flow-dark.gif">
    <img src="https://raw.githubusercontent.com/getyourguide/abt-core/main/assets/flow-light.gif" width="840" alt="Animation: an event in Slack, Jira or GitHub reaches a trigger and starts a run. In the workflow, a source reads the data from the tool, a prompt builds the task, and an agent decides, delegating to subagents and tools whose work converges back into one answer. An exposure then delivers the result to Slack, Jira or GitHub" />
  </picture>
</p>

*An event comes in, a trigger starts a run, the agent decides, and the result goes out where your team wants.*

abt is for teams that put agents in front of real Slack, Jira and GitHub traffic and need to change them with high confidence that nothing will break. It was built at GetYourGuide and runs in production there. It is alpha, so breaking changes can land in minor versions; the GitHub release notes call them out.

## What you get

- **Write agents as files.** An agent is a Markdown file with a little YAML on top. Tools, MCPs, budgets and middleware are a few lines of config, and custom tools are plain Python functions.
- **Catch breakage before it ships.** `abt compile` reads every file and checks that names and references line up, so a renamed agent fails there, not in production. Tests and benchmarks show whether a prompt or model change made answers better or worse.
- **Try it all on your laptop.** Run a whole Slack, Jira or GitHub workflow against a fake event and mocked data. Nothing gets posted.
- **Run it for real.** Agents react to events in Slack, Jira and GitHub, scale out across workers, and stay inside the limits you set.

## Why abt?

Plain SDK code gives you full control and leaves the wiring, tests and integrations to you. abt ships those ready-made: Slack, Jira, GitHub, Confluence, email, Datadog, Databricks and any MCP server, with Jinja templates for prompts and a compiler, tests and benchmarks that check every change before it ships. Claude Code subagents live in your Claude Code session; abt agents run unattended on events. For a one-off script, plain code is simpler.

## An agent is a file

Here's a whole agent. `agents/triage.md` has a one-line description up top and the system prompt below it. The commented lines show what else you can switch on, one line each:

```markdown
---
description: Routes a support message to the right team.
# model_id: anthropic:claude-haiku-5-5     # a different model for this agent
# tools: [lookup_order]                    # a Python function the agent can call
# subagents: [refund_specialist]           # other agents it can delegate to
# transformers: [redact_pii]               # clean up the answer before it goes out
# middleware:                              # guardrails on calls, tokens and time
#   - model_call_limit: {max_model_calls: 5}
#   - token_budget: {max_total_tokens: 50000}
---

You triage incoming support messages. Reply with the team that should handle it
(billing, refunds or engineering) and one sentence of why.
```

And here's its test, `tests/triage.yaml`. A check can be an exact match, a schema, or a plain sentence that an LLM judge answers with yes or no:

```yaml
agents:
  - agent: triage
    tests:
      - name: sends_refund_requests_to_refunds
        prompt: "Tour cancelled by the supplier, still no refund for my 84 EUR."
        says: [routes the message to refunds]
```

## Try it in five minutes

You'll need Python 3.12+ and [uv](https://docs.astral.sh/uv/). `compile`, `graph`, `docs generate` and `test --dry-run` never call the model, so you can try those without a key. A key (Anthropic by default, OpenAI, or an AWS profile for Bedrock) only matters once an agent runs.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/getyourguide/abt-core/main/assets/demo-dark.gif">
    <img src="https://raw.githubusercontent.com/getyourguide/abt-core/main/assets/demo-light.gif" width="840" alt="Terminal recording: abt init scaffolds a project, an agent is shown as a Markdown file, abt compile passes and then fails with an unknown-agent error after the analyst file is renamed, abt run and abt test call the model, and abt dispatch runs a Slack workflow with a stand-in thread and nothing posted" />
  </picture>
</p>


```bash
mkdir my-agents && cd my-agents
uv venv --python 3.13 && source .venv/bin/activate
uv pip install "abt-core[all]"

abt init                              # a two-agent starter: agents, tests, a sample prompt, profiles.yaml
abt compile                           # checks the wiring, no model call
export ANTHROPIC_API_KEY=...          # set base_url in profiles.yaml if running behind an AI gateway
abt debug                             # preflight: key, profile and one tiny live request to your LLM
abt run -s reviewer -p "Review: revenue grew 40%, no citations."   # the reviewer asks the analyst for help along the way
abt test                              # every test, LLM judges included
```

The [Quickstart](https://github.com/getyourguide/abt-core/blob/main/docs/getting-started/quickstart.md) walks through every file, and [Installation](https://github.com/getyourguide/abt-core/blob/main/docs/getting-started/installation.md) covers lighter installs. Ready to connect your tools? Keep reading.

## Connect agents to the tools you already use

A **trigger** starts a run when something happens, a **source** fetches the data your agent needs, and an **exposure** delivers the answer. Each is a small YAML file, and one workflow wires them together:

```yaml
# workflows/support_ticket.yaml
trigger:
  support_slack:                 # a new message in #support
    vars:
      channel_id: "{{ event.scope_id }}"   # hand the channel and thread to the source
      thread_ts: "{{ event.thread_id }}"
steps: [support_thread, triage_task, triage, triage_writeback]
```

Try it first. In the [Slack example](https://github.com/getyourguide/abt-core/tree/main/examples/slack-workflow), this runs the real agents against a made-up Slack thread, prints the answer and posts nothing:

```bash
abt dispatch -s summarize_thread --skip-exposures \
  --mock-source slack_thread="Tour cancelled by the supplier, still no refund for my 84 EUR."
```

Then switch it on. `abt watch run --all` listens to Slack, Jira or GitHub and runs the workflow on every event. When one process is not enough, split listening from running over Redis and add workers; with `--acks-late`, a worker that dies mid-run hands its job to another. The [watch guide](https://github.com/getyourguide/abt-core/blob/main/docs/guides/watch.md) covers scaling, health checks and observability.

## Know whether a change made it better

`abt bench` runs the same cases with your changes and without them, then compares quality and token use. Cases bring their own data, so a benchmark needs no access to your tools and posts nothing. Add it to CI and a pull request that makes answers clearly worse fails before it merges.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/getyourguide/abt-core/main/assets/bench-dark.png">
    <img src="https://raw.githubusercontent.com/getyourguide/abt-core/main/assets/bench-light.png" width="840" alt="abt bench report: your changes against main, all 10 cases still pass, quality unchanged, a typical case uses 34% fewer tokens and runs faster" />
  </picture>
</p>

*What `abt bench` prints for a tighter triage prompt: every case still passes and a typical case spends a third fewer tokens (example numbers).*

Want a cheaper model? Swap it in and the report tells you what it costs in quality before you ship it. [Benchmarks](https://github.com/getyourguide/abt-core/blob/main/docs/build/benchmarks.md) explains how to read the report.

## Contributing

Bug reports, feature requests and PRs are welcome. Easy ways in: run an [example](https://github.com/getyourguide/abt-core/tree/main/examples), tell us where the docs lost you, or add an example of your own. [CONTRIBUTING.md](https://github.com/getyourguide/abt-core/blob/main/CONTRIBUTING.md) shows how to run abt from source and open a PR. We follow the [Code of Conduct](https://github.com/getyourguide/abt-core/blob/main/CODE_OF_CONDUCT.md). If you've found a security issue, please read [SECURITY.md](https://github.com/getyourguide/abt-core/blob/main/SECURITY.md) instead of opening a public issue.

## License

Copyright 2026 GetYourGuide GmbH.

Apache License 2.0. See [LICENSE](https://github.com/getyourguide/abt-core/blob/main/LICENSE).
