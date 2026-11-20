---
description: Smoke test for workflow transformers (assert + llm_rewrite).
tags:
- smoke
transformers:
- transformer_smoke_check_ok
- transformer_smoke_rewrite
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
