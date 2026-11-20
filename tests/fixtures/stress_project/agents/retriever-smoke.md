---
description: Smoke test for retriever step (requires abt-core[web-search] for live
  runs)
tags:
- smoke
retrievers:
- retriever_smoke_web_context
tools: []
skills:
- /.agents/skills/
on_success:
- SmokeAuditHandler:
    label: model-leaf-success
- SmokeAsyncNotifyHandler:
    channel: '#model-leaf'
- SmokeBoomHandler:
    message: demo-boom
---

You are model-leaf (leaf). if someone asks you about brazil, talk about samba only
