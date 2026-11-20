"""Compact human-readable token counts for CLI footnotes and progress rows."""


def tokens_in_out_phrase(input_tokens: int, output_tokens: int) -> str:
    """e.g. ``1,234 in · 56 out`` — use after ``Tokens used:`` so *in/out* mean tokens."""
    return f"{input_tokens:,} in · {output_tokens:,} out"
