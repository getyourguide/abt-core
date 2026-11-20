"""``scaffold_advanced``: Slack-incident multi-agent workflow (workflows/) + sources/exposures/transformers."""

from __future__ import annotations

import textwrap
from pathlib import Path

from abt.commands.init_templates._common import (
    TouchFn,
    WriteFn,
    _merge_profile_credentials,
    _render_abt_yaml_advanced,
)


def _write_advanced_agents(write: WriteFn) -> None:
    write(
        "agents/supervisor.md",
        textwrap.dedent("""\
            ---
            description: >-
              Incident head: runs last in workflows/incident_response.yaml's workflow, after the
              `investigate_incident` prompt node folds in `researcher`, `responder`, and the
              `slack_thread`/`linked_jira` source nodes — see workflows/incident_response.yaml for the
              run order, not this file. Uses severity_classifier; sees every predecessor's output
              (topology, not a config setting). Its own output then dispatches through the `slack_reply`
              exposure sink node (also declared in that workflow, not on this agent).
            tools:
              - severity_classifier
            output_schema: incident_response.IncidentResponse
            retrievers:
              - jira_tickets
              - confluence_docs
            transformers:
              - to_canonical_json
              - redact_pii
              - format_slack
              - verify_response
            middleware:
              - run_timeout:
                  graceful_timeout_seconds: 480
              - model_call_limit:
                  max_model_calls: 20
              - token_budget:
                  max_total_tokens: 180000
            tags:
              - incident
              - supervisor
            ---

            {{ context.local('incident/playbook') }}

            Upstream chain (see workflows/incident_response.yaml): `researcher` then `responder` run before the
            `investigate_incident` prompt node, which composes this agent's turn — their output is folded into
            this agent's context automatically.

            You are the supervisor. Synthesize upstream work into **JSON only** matching your output_schema
            (severity, summary, action_items, references). Use severity_classifier once if the user message
            is ambiguous about severity.
        """),
    )

    write(
        "agents/researcher.md",
        textwrap.dedent("""\
            ---
            description: >-
              Investigates symptoms and correlates Slack thread text with retrieved Jira and Confluence context.
            tools: []
            middleware:
              - run_timeout:
                  graceful_timeout_seconds: 240
              - model_call_limit:
                  max_model_calls: 12
              - token_budget:
                  max_total_tokens: 120000
            tags:
              - incident
              - research
            ---

            You are the researcher. Read the user message and any retrieved context in the prompt.
            Reply with a concise bullet list of hypotheses and evidence (plain text, not JSON).
        """),
    )

    write(
        "agents/responder.md",
        textwrap.dedent("""\
            ---
            description: >-
              Drafts the customer-facing incident message. workflows/incident_response.yaml runs this after `researcher` and
              before `supervisor` — this agent has no dependency fields of its own.
            tools: []
            middleware:
              - run_timeout:
                  graceful_timeout_seconds: 180
              - model_call_limit:
                  max_model_calls: 8
              - token_budget:
                  max_total_tokens: 80000
            tags:
              - incident
              - response
            ---

            Research context (from `researcher`, which workflows/incident_response.yaml runs immediately before this agent).

            You are the responder. Produce a short draft reply suitable for Slack (plain text).
        """),
    )


def _write_advanced_workflows(write: WriteFn) -> None:
    write(
        "workflows/incident_response.yaml",
        textwrap.dedent("""\
            # One workflow per file under workflows/ (same convention as agents/, sources/,
            # exposures/, triggers/): expresses multi-agent run order — there is no per-agent
            # ordering field on agents/*.md, that job belongs entirely here. The filename stem
            # ("incident_response") is this workflow's name; add a top-level name: key to override it.
            #
            # `slack_thread`/`linked_jira` are source NODES (names under sources/), not fields on
            # `supervisor` — they fetch in parallel with the researcher/responder chain.
            # `investigate_incident` is a prompt NODE (stem of prompts/investigate_incident.md, not a
            # field on any agent) that composes the turn `supervisor` sees once every one of its
            # predecessors (researcher -> responder, slack_thread, linked_jira) has completed.
            description: Investigate, draft a response, then synthesize the final incident JSON.
            edges:
              - [START, slack_thread]
              - [START, linked_jira]
              - [START, researcher]
              - [researcher, responder]
              - [responder, investigate_incident]
              - [slack_thread, investigate_incident]
              - [linked_jira, investigate_incident]
              - [investigate_incident, supervisor]
              - [supervisor, slack_reply]
              - [slack_reply, END]
        """),
    )


def _write_advanced_contracts(write: WriteFn) -> None:
    write(
        "contracts/incident_response.py",
        textwrap.dedent("""\
            \"\"\"Structured output for the incident supervisor (``output_schema: incident_response.IncidentResponse``).\"\"\"

            from __future__ import annotations

            from pydantic import BaseModel


            class IncidentResponse(BaseModel):
                severity: str
                summary: str
                action_items: list[str]
                references: list[str]
        """),
    )


def _write_advanced_prompts(write: WriteFn) -> None:
    write(
        "prompts/investigate_incident.md",
        textwrap.dedent("""\
            # Incident investigation

            Slack thread (from source fetch):

            {{ upstream('slack_thread') }}

            ## Linked Jira issue (optional)

            When ``issue_key`` is set (``--vars 'issue_key: PROJ-123'``), the ``linked_jira`` source fetches it;
            otherwise this section is empty.

            {{ upstream('linked_jira') }}

            User instruction: summarize impact, likely cause, and next steps. Jira search and Confluence search
            results are appended below by the retrievers after this message is composed.
        """),
    )

    write(
        "prompts/slack_format.md",
        textwrap.dedent("""\
            The text below is **canonical JSON** from the incident supervisor (after the `json_extract` transformer runs).
            Turn it into Slack **mrkdwn** for humans:

            - Use *bold* for severity and key terms
            - Use bullet points (- ) for action items
            - Keep it concise (max 500 words)
            - Start with a severity emoji: :red_circle: critical, :large_orange_circle: high, :large_yellow_circle: medium
        """),
    )


def _write_advanced_context(write: WriteFn) -> None:
    write(
        "context/incident/playbook.md",
        textwrap.dedent("""\
            # Incident playbook (context/)

            1. Confirm user impact and blast radius.
            2. Check recent deploys and dependencies.
            3. Link to tickets and docs found in retrieved context.
            4. Propose mitigations and owners.
        """),
    )

    write(
        "context/setup/prerequisites.md",
        textwrap.dedent("""\
            # Prerequisites — Slack incident assistant

            ## Pip extras

            ```bash
            uv pip install 'abt-core[slack,jira,confluence] @ git+https://github.com/getyourguide/abt-core.git'
            ```

            ## Credentials

            Add `credentials.slack` and `credentials.atlassian` under your profile target in `profiles.yaml`
            (see generated stubs). Set `SLACK_BOT_TOKEN` and `ATLASSIAN_API_TOKEN` in your environment or replace
            the `{{ env_var(...) }}` calls.

            ## Example run

            ```bash
            abt dispatch -s incident_response --project-root . --vars '{channel_id: C01234567, thread_ts: "1234567890.123456"}'
            ```

            Optional template variables (see `abt.yaml` → `vars:`):

            - `issue_key` — when set, fetches that Jira issue via the `linked_jira` source
            - `jira_projects` — comma-separated project keys to scope **Jira search** (retriever)
            - `confluence_spaces` — comma-separated space keys to scope **Confluence search** (retriever)

            Project **`config:`** sets default recursion limits; run budgets (timeouts, model-call caps, token budgets) are declared via `config.middleware` or per-agent `middleware:` frontmatter (see **Configuration** in the abt-core docs).

            Use `abt graph incident_response` to inspect the topology without calling external APIs.

            ## Agent graph

            **`workflows/incident_response.yaml`** declares the `incident_response` workflow: **`slack_thread`** and
            **`linked_jira`** are source nodes that fetch in parallel with the **`researcher`** → **`responder`** agent
            chain; the **`investigate_incident`** prompt node waits on all three and composes **`supervisor`**'s turn,
            which then dispatches through the **`slack_reply`** exposure sink node.
            Run `abt graph incident_response --project-root .` to render this topology.

            ## Workflow shape

            **Source nodes** (`slack_thread`, `linked_jira`) → **workflow agents** (`researcher` → `responder`) →
            **prompt node** (`investigate_incident`) → composed prompt → **retrievers** (Jira + Confluence, with
            prompt transforms and optional `query:`) → **`supervisor`** →
            **transformers** (`json_extract` → `pii_redact` → `llm_rewrite` → `assert`) → **Slack exposure**.
        """),
    )


def _write_advanced_sources(write: WriteFn) -> None:
    write(
        "sources/slack_thread.yaml",
        textwrap.dedent("""\
            name: slack_thread
            type: slack_thread
            description: Fetch the Slack thread that triggered this incident run
            credentials: slack
            tags:
              - incident
              - slack
            config:
              channel_id: "{{ var('channel_id') }}"
              thread_ts: "{{ var('thread_ts') }}"
              max_messages: 50
            freshness:
              on_missing_vars: error
              on_missing_credentials: error
        """),
    )

    write(
        "sources/linked_jira.yaml",
        textwrap.dedent("""\
            name: linked_jira
            type: jira_issue
            description: Optional primary ticket tied to the thread (skip when issue_key is empty)
            credentials: atlassian
            tags:
              - incident
              - jira
            config:
              issue_key: "{{ var('issue_key', '') }}"
              include_comments: true
              max_comments: 15
            freshness:
              on_missing_vars: warn
              on_missing_credentials: warn
        """),
    )


def _write_advanced_exposures(write: WriteFn) -> None:
    write(
        "exposures/slack_reply.yaml",
        textwrap.dedent("""\
            name: slack_reply
            description: Post the investigation summary back to the Slack thread
            type: slack
            credentials: slack
            tags:
              - incident
              - slack
            config:
              channel_id: "{{ var('channel_id') }}"
              thread_ts: "{{ var('thread_ts', '') }}"
            freshness:
              on_missing_vars: error
              on_missing_credentials: error
        """),
    )


def _write_advanced_retrievers(write: WriteFn) -> None:
    write(
        "retrievers/jira_tickets.yaml",
        textwrap.dedent("""\
            name: jira_tickets
            description: Search Jira for tickets related to the incident (optionally scoped by project keys).
            type: jira_search
            credentials: atlassian
            query: "{{ task() }}"
            prompt_transform: [llm_rewrite, multi_query]
            prompt_transform_config:
              num_variants: 2
              include_original: false
            config:
              max_results: 10
              projects: "{{ var('jira_projects', '') }}"
        """),
    )

    write(
        "retrievers/confluence_docs.yaml",
        textwrap.dedent("""\
            name: confluence_docs
            description: Search Confluence for docs related to the incident (optionally scoped by space keys).
            type: confluence_search
            credentials: atlassian
            query: "{{ task() }}"
            prompt_transform: [llm_rewrite, multi_query]
            prompt_transform_config:
              num_variants: 2
              include_original: false
            config:
              max_results: 8
              spaces: "{{ var('confluence_spaces', '') }}"
              include_body: true
        """),
    )


def _write_advanced_transformers(write: WriteFn) -> None:
    write(
        "transformers/to_canonical_json.yaml",
        textwrap.dedent("""\
            name: to_canonical_json
            description: Extract canonical JSON from the supervisor's output.
            type: json_extract
        """),
    )

    write(
        "transformers/redact_pii.yaml",
        textwrap.dedent("""\
            name: redact_pii
            description: Redact emails, IPs, and phone numbers before formatting for Slack.
            type: pii_redact
            config:
              types: [email, ip, phone]
              strategy: redact
        """),
    )

    write(
        "transformers/format_slack.yaml",
        textwrap.dedent("""\
            name: format_slack
            description: Rewrite canonical JSON into Slack mrkdwn using the slack_format prompt.
            type: llm_rewrite
            prompt: slack_format
        """),
    )

    write(
        "transformers/verify_response.yaml",
        textwrap.dedent("""\
            name: verify_response
            description: Sanity check — warns (does not block) if the formatted reply drops the severity field.
            type: assert
            config:
              checks:
                contains: [severity]
              on_fail: warn
        """),
    )


def _write_advanced_tools(write: WriteFn) -> None:
    write(
        "tools/severity_classifier.py",
        textwrap.dedent("""\
            \"\"\"Heuristic severity hint for the advanced ``abt init`` template.\"\"\"

            from __future__ import annotations

            from abt import tool


            @tool
            def severity_classifier(text: str) -> str:
                \"\"\"Return a coarse severity label (critical/high/medium/low) from *text* heuristics.\"\"\"
                lower = text.lower()
                if any(w in lower for w in ("outage", "down", "sev0", "critical")):
                    return "critical"
                if any(w in lower for w in ("degraded", "error", "sev1", "high")):
                    return "high"
                if any(w in lower for w in ("slow", "timeout", "warning")):
                    return "medium"
                return "low"
        """),
    )


def _write_advanced_tests(write: WriteFn) -> None:
    write(
        "tests/supervisor.yaml",
        textwrap.dedent("""\
            agents:
              - agent: supervisor
                tests:
                  - name: structured_incident_json
                    prompt: "User reports elevated 5xx on checkout. Thread is empty. Summarize as incident JSON."
                    contains: [severity]
                    says: ["is JSON with severity, summary, and action-related fields"]
        """),
    )
    write(
        "tests/researcher.yaml",
        textwrap.dedent("""\
            agents:
              - agent: researcher
                tests:
                  - name: lists_hypotheses
                    prompt: "Symptoms: timeouts on /api/cart. What might be wrong?"
                    contains: [timeout]
                    matches: ["(?i)hypothesis|likely|check"]
        """),
    )


def scaffold_advanced(
    root: Path,
    write: WriteFn,
    touch: TouchFn,
    *,
    profile_key: str,
    provider: str,
    with_tests: bool,
    provider_params: dict[str, str],
) -> None:
    from abt.commands.init import _render_profiles_yaml

    write("abt.yaml", _render_abt_yaml_advanced(profile_key))
    _write_advanced_agents(write)
    _write_advanced_workflows(write)
    _write_advanced_contracts(write)
    _write_advanced_prompts(write)
    _write_advanced_context(write)
    _write_advanced_sources(write)
    _write_advanced_exposures(write)
    _write_advanced_retrievers(write)
    _write_advanced_transformers(write)
    _write_advanced_tools(write)

    if with_tests:
        _write_advanced_tests(write)

    base_profiles = _render_profiles_yaml(profile_key, provider, provider_params)
    merged = _merge_profile_credentials(base_profiles, profile_key)
    write(
        "profiles.yaml",
        "# Generated by abt init — edit credentials; this file is gitignored.\n" + merged,
    )

    touch("few_shots/.gitkeep")
    touch("macros/.gitkeep")


__all__ = ["scaffold_advanced"]
