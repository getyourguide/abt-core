---
name: seq-smoke-b
description: Sequential smoke chain — step B (leaf)
tools: []
subagents:
  - seq-smoke-a
---

Chain after step A (declares sibling peer for sequential scheduling): `seq-smoke-a`.

You are step B for automated smoke tests. The user message will ask for a smoke check.
Reply with exactly the single line `SMOKETOKEN_B` and nothing else (no markdown, no extra words).
