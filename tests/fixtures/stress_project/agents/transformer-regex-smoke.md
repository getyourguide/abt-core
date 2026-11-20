---
description: Smoke — regex_replace chain + assert transformer.
tags:
- smoke
transformers:
- transformer_regex_smoke_strip_prefix
- transformer_regex_smoke_strip_suffix
- transformer_regex_smoke_verify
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
