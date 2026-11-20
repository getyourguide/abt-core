---
name: quad-smoke-head-deepagent
description: >-
  Deepagent-mode head depending on four upstream deepagent leaves.
  Run with ``abt run -s +quad-smoke-head-deepagent -p "…"`` so all four upstreams are delegated.
tools: []
subagents:
  - quad-smoke-1
  - quad-smoke-2
  - quad-smoke-3
  - quad-smoke-4
---

Run these upstream analysts in order (each completes before the next):

`quad-smoke-1`

`quad-smoke-2`

`quad-smoke-3`

`quad-smoke-4`

You are the coordinator. After all four complete, reply in one short sentence that lists every `QUADTOKEN_*` token you see in the thread (ONE, TWO, THREE, FOUR).
