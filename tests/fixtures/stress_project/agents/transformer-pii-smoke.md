---
description: Smoke — pii_redact (email) + assert.
tags:
- smoke
transformers:
- transformer_pii_smoke_redact
- transformer_pii_smoke_verify_redacted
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
