---
description: >-
  Sequential head with contract; upstream contract-seq-leaf also uses a contract.
  ``abt run -s contract-seq-head`` always runs its full ``subagents:`` chain —
  ``abt run`` has no isolation mode.
tools: []
output_schema: smoke_answer.SmokeAnswer
subagents:
  - contract-seq-leaf
---

Upstream analyst: `contract-seq-leaf`.

You are contract-seq-head. Use upstream JSON when reasoning; your final reply must be JSON matching your contract.

