# E2E Slack playbook

Compiled context for `e2e-slack-investigator` smoke runs. The body below uses Jinja so
`abt compile` exercises template rendering in `context/**/*.md`, not only in agents.

{% set _priority = 'deterministic_short_replies' %}

## Behaviour

{% if _priority == 'deterministic_short_replies' %}
- Prefer **short**, **stable** assistant output (easier to diff in CI and Slack threads).
- When the user message is a smoke test, acknowledge and return the two-line format the agent is instructed to use.
{% else %}
- Fallback branch (should not run for this playbook).
{% endif %}

## Reference

This document is loaded with `context.local('e2e_slack_playbook', …)` from the E2E Slack investigator agent.
