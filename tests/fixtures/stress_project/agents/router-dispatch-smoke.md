---
description: >-
  Smoke test for an LLM router classifying on a raw fetched source. Reads the
  slack_thread payload and dispatches to a per-route agent + prompts (or a
  canned response / silent discard).
model_id: bedrock_converse:eu.anthropic.claude-haiku-4-5-20251001-v1:0
tags:
  - smoke
  - router
---

You are a message classifier. Read the Slack thread below and classify it into the
most appropriate route.
