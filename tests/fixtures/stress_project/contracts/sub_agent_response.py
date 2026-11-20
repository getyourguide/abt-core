"""Shared structured output contract for mock-brain sub-agents."""

from __future__ import annotations

from pydantic import BaseModel, Field


class SubAgentResponse(BaseModel):
    answer: str = Field(
        description=(
            "Your complete, detailed answer to the question. Include all relevant findings, "
            "explanations, code snippets, step-by-step instructions, and caveats. "
            "Do NOT summarise or compress — the parent agent reads this field verbatim to "
            "compose the final response. Write as if replying directly to the user."
        ),
    )
    references: list[str] = Field(
        default_factory=list,
        description=(
            "URLs or document titles that directly support your answer: Confluence page URLs, "
            "GitHub PR/file links, docs, runbook names. Empty if none found."
        ),
    )
    hardships: list[str] = Field(
        default_factory=list,
        description=(
            "Real blockers you hit during this investigation. Examples: tool returned an error, "
            "system was inaccessible (OpenSearch, GitHub 403, S3 empty), question not covered by "
            "any loaded doc, ownership ambiguous, schema missing, search returned 0 results. "
            "Only list actual obstacles encountered — not hypothetical ones. Empty if none."
        ),
    )
