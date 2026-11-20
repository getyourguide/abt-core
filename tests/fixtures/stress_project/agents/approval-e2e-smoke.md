---
name: approval-e2e-smoke
description: >-
  E2E smoke test for external Slack approval gate.
  Answers "what is your name?" with a confirmation-required tool call,
  pauses for human approval in the Slack thread, then resumes.
temperature: 0.0
tags:
  - e2e
  - approvals
  - slack
tools:
  - echo_message
  - delete_records:
      confirmation_required: true
      approval_timeout: 300
      on_approval_timeout: deny
      on_missing_gate: deny
approvals:
  use: slack_hitl
  options:
    thread_ts: "{{ var('thread_ts') }}"
  allowed_approvers:
    # Testing group-based authorization via the Slack usergroup handle.
    # users:
    #   - "U_EXAMPLE_USER_ID"
    groups:
      - "mock-team"  # mock platform team
---

You are a smoke-test agent validating the external-approval gate.
When asked to run a smoke test, call `delete_records` with the exact parameters given.
Do not ask for confirmation — the approval gate handles that automatically.
After the tool returns, report the result in one sentence.
