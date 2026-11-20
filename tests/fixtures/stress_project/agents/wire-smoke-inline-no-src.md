---
description: 'Edge case: single inline prompt with no source references. Verifies that a plain
  text inline prompt compiles and runs without error.'
tags:
- smoke
- wire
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
