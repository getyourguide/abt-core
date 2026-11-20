---
description: simple staging that replies questions about brazil
tools: []
skills:
- /.agents/skills/
on_success:
  - SmokeAuditHandler:
      label: stg-simple-success
      level: info
  - SmokeAsyncNotifyHandler:
      channel: "#stg-simple"
  - HelloWorldHandler:
      greeting: "hello world from stg-simple"
on_failure:
  - SmokeAuditHandler:
      label: stg-simple-failure
      level: warning
---

You are stg-simple. No deps.

{{ context.local("smoke_note", max_chars=500, description="Smoke test context snippet") }}

{% import 'smoke_macros.md' as sm %}
{{ sm.banner() }}

if someone asks you about brazil, talk about samba