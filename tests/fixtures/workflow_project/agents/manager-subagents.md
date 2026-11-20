---
name: manager-subagents
description: Classifies an alert's severity after delegating to its own subagents.
output_schema: incident.DetectResult
subagents: [sub-a, sub-b]
---

Consult `sub-a` and `sub-b` for their assessments, then classify the
alert's severity (high/low) and summarize what broke.
