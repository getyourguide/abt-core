---
description: Minimal workflow to exercise [WORKFLOW_COMPOSE] DEBUG lines (no retrievers/transformers/exposures).
tags:
- smoke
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
