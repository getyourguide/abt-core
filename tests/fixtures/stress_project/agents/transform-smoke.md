---
description: Smoke test for prompt_transform with web_search retriever.
tags:
- smoke
retrievers:
- transform_smoke_web_context
tools: []
skills:
- /.agents/skills/
on_success:
- SmokeAuditHandler:
    label: transform-smoke-success
- SmokeAsyncNotifyHandler
on_failure:
- SmokeAuditHandler:
    label: transform-smoke-failure
    level: warning
---

You are model-leaf (leaf). if someone asks you about brazil, talk about samba only
