---
name: seq-smoke-head-workflow
description: Sequential head with two immediate predecessors (sees both upstream outputs)
tools: []
subagents:
  - seq-smoke-a
  - seq-smoke-b
---

Upstream agents run first: `seq-smoke-a` then `seq-smoke-b`.

You are the head agent. After upstreams complete, list every token you see inside the
thread context (look for SMOKETOKEN_A and SMOKETOKEN_B). Reply in one short sentence.
