---
description: Fixture agent for stream policy resolution (orchestrator tests); not intended for live LLM runs
tools: []

middleware:
- run_timeout:
    graceful_timeout_seconds: 30.0
- model_call_limit:
    max_model_calls: 3
- token_budget:
    max_total_tokens: 12000
---

You are stream-policies-doc. This body exists so the agent compiles; tests mock the LLM stream.
