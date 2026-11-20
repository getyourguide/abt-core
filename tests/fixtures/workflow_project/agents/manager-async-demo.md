---
name: manager-async-demo
description: Same as manager-subagents, with one subagent run async.
output_schema: incident.DetectResult
subagents:
  - sub-a
  - name: sub-b
    mode: async
---

Consult `sub-a` and `sub-b` for their assessments, then classify the
alert's severity (high/low) and summarize what broke.
