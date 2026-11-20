---
description: Smoke — llm_guard (LLM-as-judge) after agent output.
tags:
- smoke
transformers:
- transformer_llm_guard_smoke_polite_check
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
