"""``scaffold_intermediate``: reviewer + analyst agents with hooks, contracts, transformers, tests."""

from __future__ import annotations

import textwrap
from pathlib import Path

from abt.commands.init_templates._common import (
    TouchFn,
    WriteFn,
    _render_abt_yaml_intermediate,
)


def scaffold_intermediate(
    root: Path,
    write: WriteFn,
    touch: TouchFn,
    *,
    profile_key: str,
    provider: str,
    with_tests: bool,
    provider_params: dict[str, str],
    with_hooks: bool = True,
) -> None:
    from abt.commands.init import _render_profiles_yaml

    write("abt.yaml", _render_abt_yaml_intermediate(profile_key, with_hooks=with_hooks))

    reviewer_header = textwrap.dedent("""\
        ---
        description: >-
          Reviews content quality. Delegates fact extraction to the analyst,
          then emits structured JSON via a Pydantic output contract.
        tools:
          - word_count
        output_schema: review_result.ReviewResult
        subagents:
          - analyst
        transformers:
          - validate_json
          - redact_pii
          - quality_gate
        middleware:
          - run_timeout:
              graceful_timeout_seconds: 120
          - model_call_limit:
              max_model_calls: 5
    """)
    if with_hooks:
        reviewer_header += textwrap.dedent("""\
            on_success:
              - ExampleAuditHandler:
                  label: reviewer-success
        """)
    reviewer_header += "---"
    write(
        "agents/reviewer.md",
        reviewer_header
        + textwrap.dedent("""

            ## Style guide

            {{ context.local('review/style_guide') }}

            ## Delegation

            When you need extracted facts before judging, involve the `analyst`.

            You are reviewing content on behalf of {{ var('reviewer_org') }}.
            You are the reviewer. Output **JSON only** matching your output_schema (score, verdict, issues).
            Use the analyst's output and the style guide. If you use the word_count tool, call it at most once.
        """),
    )

    write(
        "agents/analyst.md",
        textwrap.dedent("""\
            ---
            description: Extract key facts and a one-paragraph summary from the user's document.
            tools: []
            output_schema:
              title: AnalysisResult
              properties:
                facts:
                  type: array
                  items:
                    type: string
                  description: Key factual statements extracted from the document.
                summary:
                  type: string
                  description: A one-paragraph summary of the document.
                confidence:
                  type: number
                  description: How confident you are in this analysis, from 0 (low) to 1 (high).
                complexity:
                  type: number
                  description: >-
                    How hard the document was to analyze, from 0 (straightforward) to 1
                    (highly complex, no clear answer).
            few_shots:
              - analyst_example.yaml
            ---

            You are the analyst. Read the user message (the document to analyze).
            Reply with **JSON only** matching your output_schema (facts, summary, confidence, complexity).
        """),
    )

    write(
        "contracts/review_result.py",
        textwrap.dedent("""\
            \"\"\"Pydantic contract for the reviewer agent (``output_schema: review_result.ReviewResult``).\"\"\"

            from __future__ import annotations

            from pydantic import BaseModel


            class ReviewResult(BaseModel):
                score: float
                verdict: str
                issues: list[str]
        """),
    )

    write(
        "prompts/review_task.md",
        textwrap.dedent("""\
            Content to review (paste or describe a short draft):

            The quarterly report claims revenue grew 40% with no citations. Contact: lead@example.com

            Ask the analyst to extract facts, then produce your structured review as JSON.
        """),
    )

    write(
        "context/review/style_guide.md",
        textwrap.dedent("""\
            # Editorial style (context/)

            - Prefer clear, neutral tone.
            - Flag missing citations for quantitative claims.
            - Treat contact emails as sensitive in downstream channels (PII).
        """),
    )

    write(
        "macros/formatting.md",
        textwrap.dedent("""\
            {% macro checklist(items) -%}
            {% for item in items -%}
            - [ ] {{ item }}
            {% endfor -%}
            {%- endmacro %}
        """),
    )

    write(
        "transformers/validate_json.yaml",
        textwrap.dedent("""\
            name: validate_json
            description: Extract canonical JSON from the reviewer's output (must run before redact_pii).
            type: json_extract
        """),
    )

    write(
        "transformers/redact_pii.yaml",
        textwrap.dedent("""\
            name: redact_pii
            description: Redact emails and phone numbers from the reviewer's output.
            type: pii_redact
            config:
              types: [email, phone]
              strategy: redact
        """),
    )

    write(
        "transformers/quality_gate.yaml",
        textwrap.dedent("""\
            name: quality_gate
            description: Optional LLM quality gate — warns (does not block) if the review doesn't look structured.
            type: llm_guard
            config:
              criteria: "The text is JSON (or clearly contains JSON) with numeric score and a verdict field."
              on_fail: warn
        """),
    )

    write(
        "tools/word_count.py",
        textwrap.dedent("""\
            \"\"\"Sample tool for the intermediate ``abt init`` template.\"\"\"

            from __future__ import annotations

            from abt import tool


            @tool
            def word_count(text: str) -> str:
                \"\"\"Return the number of whitespace-separated words in *text*.\"\"\"
                return str(len(text.split()))
        """),
    )

    write(
        "few_shots/analyst_example.yaml",
        textwrap.dedent("""\
            - human: |
                Document: We shipped v2 on time. No blockers.
            - agent: |
                {"facts": ["v2 shipped on time", "no blockers reported"],
                 "summary": "Release completed without issues.",
                 "confidence": 0.9,
                 "complexity": 0.1}
        """),
    )

    if with_tests:
        write(
            "tests/reviewer.yaml",
            textwrap.dedent("""\
                agents:
                  - agent: reviewer
                    tests:
                      - name: produces_structured_review
                        prompt: "Review this text: 'The quick brown fox jumps over the lazy dog.'"
                        contains: [score]
                        says: ["is JSON (or clearly contains JSON) with score, verdict, and issues"]
                        matches: ['"verdict"\\s*:\\s*"']
                        json_schema:
                          type: object
                          required: [score, verdict, issues]
                        python: ['"score" in text and "verdict" in text']
            """),
        )
        write(
            "tests/analyst.yaml",
            textwrap.dedent("""\
                agents:
                  - agent: analyst
                    tests:
                      - name: extracts_facts
                        prompt: "Document: Revenue is up. No risks noted."
                        contains: [facts]
                        says: ["is JSON mentioning facts, a summary, a confidence score, and a complexity score"]
                        json_schema:
                          type: object
                          required: [facts, summary, confidence, complexity]
            """),
        )

    if with_hooks:
        write(
            "handlers/example_audit.py",
            textwrap.dedent('''\
                """Example lifecycle handler — writes an audit line when the reviewer run finishes."""

                from __future__ import annotations

                from typing import Any

                from abt.sdk import Handler


                class ExampleAuditHandler(Handler):
                    """Log a short audit line; accepts a ``label`` kwarg from frontmatter."""

                    timeout_seconds = 5.0
                    fail_silent = True

                    def __init__(self, *, label: str = "default") -> None:
                        self.label = label

                    def run(self, **context: Any) -> None:
                        abt = context["abt"]
                        event = context.get("event", "?")
                        scope = context.get("scope", "?")
                        name = context.get("agent_name") or context.get("workflow_name") or "run"
                        elapsed = context.get("elapsed_seconds")
                        abt.log.info(
                            "handler[%s] %s/%s %s (elapsed=%.2fs)",
                            self.label,
                            scope,
                            event,
                            name,
                            float(elapsed or 0.0),
                        )
            '''),
        )

    write(
        "profiles.yaml",
        _render_profiles_yaml(profile_key, provider, provider_params),
    )


__all__ = ["scaffold_intermediate"]
