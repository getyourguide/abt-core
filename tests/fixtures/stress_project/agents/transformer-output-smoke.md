---
description: Docs/lineage visual — agent with post-agent transformer then Jira exposure (transformer
  satellites sit between agent and exposure in the graph).
tags:
- smoke
transformers:
- transformer_output_smoke_verify_ok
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
