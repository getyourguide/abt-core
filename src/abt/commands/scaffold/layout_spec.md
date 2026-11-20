## Project layout (all paths are relative to the project root)
workflows/<name>.yaml   One file per workflow. Needed whenever a plan fetches a source, delivers
                        through an exposure, OR has MORE THAN ONE agent (see "Multi-agent
                        workflows" below). Sources and exposures are workflow nodes, not agent
                        fields, so even a single-agent "fetch then run" plan needs a one-agent
                        workflow. The filename stem is the workflow name; a top-level `name:`
                        key overrides it.
agents/<name>.md        Markdown file: YAML frontmatter + system prompt body. Owns its own
                        retrievers/transformers (see below) — NOT sources, exposures,
                        or triggers; all three are wired in via `workflows/` instead (see below).
                        There is no per-agent branching field: `subagents:` means "this agent
                        may delegate to that one as a tool", never "runs before/after".
                        Multi-agent order/branching is expressed once, under `workflows/`.
sources/<name>.yaml     Reusable fetch spec (fetched when this name appears as a workflow node,
                        before the downstream agent's prompt is composed).
exposures/<name>.yaml   Reusable delivery spec (dispatched when this name appears as a workflow
                        node, after the agent upstream of it completes).
retrievers/<name>.yaml  Reusable RAG-enrichment spec (runs before the agent's model call).
transformers/<name>.yaml Reusable output-shaping spec (runs after the agent, before exposures).
triggers/<name>.yaml    Reusable event-source spec that fires `abt watch` (cron/slack/github/jira).
prompts/<name>.md       Plain-Markdown user-message template, a workflow node listed in `edges:`.
tests/<name>.yaml       Test suite: a prompt per case plus checks (says, contains, output, ...).
tools/<name>.py         Python module; every top-level `@tool`-decorated (`from abt import tool`)
                        function in it is auto-registered by its function name.
The filename stem is the resource name; `name:` in YAML (if present) must match it.
This list is exhaustive.

## Workflow order
Every plan is laid out in this order — a bare agent with no source/multi-agent needs is the
degenerate one-node case of the same shape:

    trigger (optional) -> source node(s) (optional) -> prompts (+ retrievers) -> agent
      -> transformers (optional) -> exposure node(s) (optional)

- `trigger:` (optional, singular) lives on the workflow (see "Multi-agent workflows" below)
  and fires it from `abt watch` (ignored by `abt dispatch`). Even a single-agent plan that
  needs a trigger gets a one-node `workflows/<name>.yaml`.
- A source fetches when its `sources/<name>.yaml` file's name appears as its own node in a
  workflow's `edges:`, placed before the agent that consumes it (e.g.
  `[START, my_source], [my_source, my_agent]`) — never listed on the agent itself. Any plan
  that fetches a source therefore needs a `workflows/<name>.yaml`, even with only one agent.
- A `prompts/<name>.md` node composes the user message. List it in `edges:` between its upstream
  node (a source, or START) and the agent. `{{ upstream('name') }}` and `{{ var('name', 'default') }}`
  render THERE — never inside the agent's own markdown body (that always fails compile). Agents have
  no `prompts:` field.
- Optional `retrievers:` enrich the composed message further, still before the agent runs.
- The agent (plus any `subagents:` delegates) runs on the composed message.
- Optional `transformers:` reshape or gate the agent's final text (formatting, PII redaction,
  JSON extraction, LLM guardrails) before dispatch.
- An exposure delivers a (possibly transformed) result when its `exposures/<name>.yaml` file's
  name appears as its own node in a workflow's `edges:`, placed directly after the agent whose
  result it delivers (e.g. `[my_agent, my_exposure], [my_exposure, END]`) — never listed on the
  agent itself. Any plan that delivers a result therefore needs a `workflows/<name>.yaml`, even
  with only one agent. An exposure node may only route into another exposure (a chain) or END —
  never back into an agent.
- To reply back to wherever a trigger fired from (e.g. the same Slack thread), map the
  trigger's event fields to vars and use the same var names in both the source's and the
  exposure's `config:` — see `vars:` under `trigger:` below and the worked example.

## agents/<name>.md
---
description: One sentence, what this agent does.
tools: []                    # optional: names from tools/*.py
subagents: []                 # optional: names of other agents to delegate to
retrievers:
  - <retriever name under retrievers/>   # optional
transformers:
  - <transformer name under transformers/>   # optional
output_schema:               # optional: structured output; a workflow branch on `output.<field>` needs it
  properties:
    category:
      type: string
      enum: [billing, technical, other]
---
<system prompt body>

`output_schema:` is written inline in the agent's frontmatter, as a JSON-Schema object with `properties:`.
It has no file of its own: never create a `contracts/` file for it (only the folders listed above are allowed).

`retrievers:`/`transformers:` are YAML LISTS of resource names (never inline blocks) — each
name must match a file under the matching directory above. There is no `sources:`/`exposures:`
key on an agent: sources, exposures and prompts are all workflow nodes (see "Workflow order" above).
Unknown top-level keys are rejected at compile time. Every `{{ var(...) }}` call — in a
prompts/*.md file AND in any source's/exposure's config: block this plan actually uses — MUST
include a default (the second argument): `abt compile` requires a value for every var it finds
with no default, from vars.yaml/abt.yaml `vars:`/--vars, and this plan controls none of those.
This still applies to a var a `trigger:` supplies at dispatch time (e.g. `channel_id`,
`thread_ts`) — give it a compile-time default anyway; the trigger's real value overrides it at
dispatch.

## tools/<name>.py
from abt import tool

@tool
def my_tool_name(some_arg: str) -> str:
    '''One-line docstring — the model reads this to decide when to call the tool.'''
    return f"result for {some_arg}"
List `my_tool_name` (the function name) under the agent's `tools:` in frontmatter.
Only `@tool`-decorated functions are registered — plain functions are ignored.

## sources/<name>.yaml, exposures/<name>.yaml, retrievers/<name>.yaml (same shape,
## different `type:` values — see the type lists below)
name: <name>
type: <provider type>
description: ...
credentials: <credentials namespace in profiles.yaml, e.g. slack, atlassian, github>
config:
  some_field: "{{ var('some_var', 'default') }}"
freshness:
  on_missing_vars: error
  on_missing_credentials: error

__TYPE_LISTS__
Only use a `type:` from the lists above for the resource kind you're writing — they are
the only ones with a resolvable provider in this project right now; when unsure, prefer
`type: local` for an exposure and omit the source node entirely rather than inventing a fetch
type.

## transformers/<name>.yaml (referenced by an agent's `transformers:` list)
name: <name>
type: llm_rewrite            # or assert, json_extract, pii_redact, regex_replace, llm_guard
system_prompt: <inline text>   # llm_rewrite only — instruction text, defined right here
# prompt: <prompt stem>        # llm_rewrite only, alternative to system_prompt — a prompts/<stem>.md file, mutually exclusive
Multiple transformer refs on one agent run in list order, each on the previous step's output text.

## triggers/<name>.yaml (referenced by a workflow's `trigger:` field)
name: <name>
type: cron                    # or slack, github, jira
enabled: true                 # dormant (false) by default — must be explicitly armed
config:
  schedule: "0 9 * * *"        # cron: 5-field minute/hour/day/month/weekday, UTC
One of the following `config:` shapes depending on `type:`:
type: slack   -> config: {channel_ids: [C0EXAMPLE01], events: [message]}   # events: message, thread_reply
type: github  -> config: {repo: org/repo, events: [pull_request]}
type: jira    -> config: {jql: "project = ENG", watch: [{field: status, to: "In Progress"}]}
A workflow's `trigger: <name>` ref may bind `vars:` mapping event fields into node-run vars,
e.g. `trigger: {my_trigger: {vars: {fired_at: "{{ event.raw.fire_time }}"}}}` for cron. For
Slack, `{{ event.scope_id }}` is the channel and `{{ event.thread_id }}` is the thread ts — map
both to vars and reuse those same var names in the source's and exposure's `config:` so a reply
lands back in the thread the trigger fired from (see the worked example below).

## Multi-agent / source-fetching workflows: workflows/<name>.yaml
There is no per-agent `mode:`/branching field, and no per-agent `sources:` field. To fetch a
source, run more than one agent, or branch between agents, declare one file per workflow under
`workflows/` (the filename stem is the workflow name; add a top-level `name:` key to override
it):

# workflows/<workflow_name>.yaml
description: <what this workflow does>
trigger: <trigger name under triggers/>          # optional — fires this workflow from `abt watch`
edges:
  - [START, <my_source>]                          # a source node: fetches before the agent runs
  - [<my_source>, <agent_a>]                      # <my_source> must be a name under sources/
  - [<agent_a>, <agent_b>]                        # then always run agent_b
  - from: <agent_b>                               # conditional edge: branch on agent_b's own
    when: "{{ output.<field> }}"                  #   output_schema field (agent_b MUST declare
    cases:                                        #   an output_schema with that field)
      <value_1>: <agent_c>                        # exact-match case -> next agent
      <value_2>: { respond: "<canned reply text>" } # or a terminal literal response (no agent)
    default: <agent_d>                            # required — target when no case matches
  - [<agent_c>, <my_exposure>]                    # an exposure node: delivers agent_c's result
  - [<my_exposure>, END]                          # <my_exposure> must be a name under exposures/
  - [<agent_d>, END]

- `START` and `END` are reserved sentinel names (never real agents, sources, or exposures) —
  every path must start at `START` and terminate at `END` (or a `{respond: ...}` case/default
  target, which also terminates that path).
- A node in `edges:` is an agent (a name under `agents/`), a source (a name under `sources/`),
  or an exposure (a name under `exposures/`) — never more than one of the three, and every node
  other than `START`/`END` must resolve to exactly one. A source node has no
  `output_schema`/branching of its own; it only fetches and hands its result to
  `{{ upstream('name') }}` in the next `prompts/*.md` node. An exposure node has no
  `output_schema`/branching either; it only delivers its immediate predecessor's result and
  may route only into another exposure (a chain) or `END` — never into an agent.
- A plain edge `[from, to]` is unconditional: `to` always runs after `from`.
- A conditional edge (`from:`/`when:`/`cases:`/`default:`) is the only way to branch:
  `agent_b` runs once (it is a completely normal agent — plain markdown body, no prompt field
  of its own, NOT special), then the workflow reads
  `output.<field>` from its `output_schema`-validated result and picks exactly one case (or
  `default` if nothing matches). Every case value under `cases:` is compared for equality;
  for `gt`/`gte`/`lt`/`lte`/`ne`/`in`/`not_in` comparisons, use the explicit
  `conditions: [{field, op, value, to}]` form instead of `when:`/`cases:`.
- For a simple, unconditional, linear chain you may write `steps: [a, b, c]` instead of
  `edges:` — it desugars to `[START, a] -> [a, b] -> [b, c] -> [c, END]`. A source node may
  appear anywhere in that list too.
- A workflow never needs `subagents:` on its agents to express order — `subagents:` on an agent is
  a completely separate, unrelated mechanism (tool-delegation), and mixing the two concepts
  produces broken plans.

## tests/<name>.yaml
agents:
  - agent: <agent name>
    tests:
      - name: <case name>
        prompt: "..."
        says: ["<what a good answer does, in plain words>"]
        contains: ["<exact text that must appear>"]

## Worked example 1 (Slack source -> prompt -> agent -> Confluence exposure, no trigger)
### sources/slack_thread.yaml
name: slack_thread
type: slack_thread
credentials: slack
config:
  channel_id: "{{ var('channel_id', 'C0EXAMPLE01') }}"
  thread_ts: "{{ var('thread_ts', '0') }}"

### exposures/confluence_page.yaml
name: confluence_page
type: confluence
credentials: atlassian
config:
  space_key: "{{ var('confluence_space_key', 'MOCK') }}"
  title: "{{ var('confluence_page_title', 'Report') }}"
  parent_path: "{{ var('confluence_parent_path', 'Reports') }}"

### prompts/investigate_alert_task.md
Investigate this Slack thread and summarize the root cause:

{{ upstream('slack_thread') }}

### agents/investigator.md
---
description: Investigates an alert thread and writes up findings.
---
You are an incident investigator. Be concise and cite evidence from the thread.

### workflows/investigate_alert.yaml
description: Fetch a Slack thread, investigate it, and post the findings to Confluence.
edges:
  - [START, slack_thread]
  - [slack_thread, investigate_alert_task]
  - [investigate_alert_task, investigator]
  - [investigator, confluence_page]
  - [confluence_page, END]

## Worked example 2 (full workflow: Slack trigger -> source -> prompt -> agent ->
## transformer -> exposure, replying into the same thread that fired the trigger)
### triggers/slack_watch.yaml
name: slack_watch
type: slack
enabled: true
credentials: slack
config:
  channel_ids: [C0EXAMPLE01]
  events: [message]

### sources/slack_thread.yaml
name: slack_thread
type: slack_thread
credentials: slack
config:
  channel_id: "{{ var('channel_id', 'C0EXAMPLE01') }}"
  thread_ts: "{{ var('thread_ts', '0') }}"

### prompts/summarize_thread.md
Summarize this Slack thread in three bullet points:

{{ upstream('slack_thread') }}

### prompts/slack_format.md
Rewrite the text above as a short Slack-formatted message (bold header, bullet points).
No preamble — return only the formatted message.

### transformers/slackify.yaml
name: slackify
type: llm_rewrite
prompt: slack_format

### exposures/slack_reply.yaml
name: slack_reply
type: slack
credentials: slack
config:
  channel_id: "{{ var('channel_id', 'C0EXAMPLE01') }}"
  thread_ts: "{{ var('thread_ts', '') }}"

### agents/summarizer.md
---
description: Summarizes a Slack thread and replies in the same thread.
transformers:
  - slackify
---
You are a Slack thread summarizer.

### workflows/summarize_thread.yaml
description: Summarize a Slack thread and reply in the same thread.
trigger:
  slack_watch:
    vars:
      channel_id: "{{ event.scope_id }}"
      thread_ts: "{{ event.thread_id }}"
edges:
  - [START, slack_thread]
  - [slack_thread, summarize_thread]
  - [summarize_thread, summarizer]
  - [summarizer, slack_reply]
  - [slack_reply, END]
