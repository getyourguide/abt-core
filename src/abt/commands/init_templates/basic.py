"""``scaffold_basic``: the smallest working project, an analyst and a reviewer that delegates to it."""

from __future__ import annotations

import textwrap
from pathlib import Path

from abt.commands.init_templates._common import (
    TouchFn,
    WriteFn,
    _render_abt_yaml_basic,
)


def scaffold_basic(
    root: Path,
    write: WriteFn,
    touch: TouchFn,
    *,
    profile_key: str,
    provider: str,
    with_tests: bool,
    provider_params: dict[str, str],
) -> None:
    from abt.commands.init import _render_profiles_yaml

    write("abt.yaml", _render_abt_yaml_basic(profile_key))

    write(
        "agents/analyst.md",
        textwrap.dedent("""\
            ---
            description: Lists the key facts in a document.
            ---

            You are the analyst. Read the user's document and list its key facts as short bullet points.
        """),
    )

    write(
        "agents/reviewer.md",
        textwrap.dedent("""\
            ---
            description: Reviews a document, asking the analyst for its key facts first.
            subagents:
              - analyst
            ---

            You are the reviewer. Ask the `analyst` for the key facts in the document, then give a
            one-paragraph verdict: is it clear, and does it back up its claims?
        """),
    )

    write(
        "prompts/review_task.md",
        textwrap.dedent("""\
            Please review this draft:

            The quarterly report says revenue grew 40%, but it cites no source for the number.
        """),
    )

    if with_tests:
        write(
            "tests/analyst.yaml",
            textwrap.dedent("""\
                agents:
                  - agent: analyst
                    tests:
                      - name: lists_facts
                        prompt: "Document: Revenue is up. No risks noted."
                        says: [lists the key facts as short bullet points]
            """),
        )
        write(
            "tests/reviewer.yaml",
            textwrap.dedent("""\
                agents:
                  - agent: reviewer
                    tests:
                      - name: gives_a_verdict
                        prompt: "Review this text: 'Revenue grew 40%, no source given.'"
                        says: [gives a short verdict about the text]
            """),
        )

    write(
        "profiles.yaml",
        _render_profiles_yaml(profile_key, provider, provider_params),
    )


__all__ = ["scaffold_basic"]
