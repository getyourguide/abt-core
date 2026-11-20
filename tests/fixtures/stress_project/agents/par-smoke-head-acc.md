---
name: par-smoke-head-acc
description: >-
  Sequential head with two independent upstreams (parallel wave); sees both, since
  two `subagents:` = two immediate predecessors. For dry-run / config tests and optional real LLM smoke.
tools: []
subagents:
  - par-smoke-leaf-a
  - par-smoke-leaf-b
---

Run analysts `par-smoke-leaf-a` and `par-smoke-leaf-b` (order in YAML is a then b).

You are the head. After upstreams complete, reply in one short sentence listing every `PARTOKEN_*` you see (A and B).
