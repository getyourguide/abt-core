"""``abt.transformer_providers`` example: literal find/replace on the final response.

Config: ``replacements: {"Acme Corp": "[REDACTED]"}``. A lightweight
alternative to ``regex_replace`` when you just need literal substitutions,
no regex syntax to get wrong.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class WordReplaceTransformer:
    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        replacements = config.get("replacements", {})
        if not isinstance(replacements, dict):
            raise ValueError("word_replace config requires a 'replacements' mapping")
        out = text
        for needle, replacement in replacements.items():
            out = out.replace(str(needle), str(replacement))
        return out


word_replace_transformer = WordReplaceTransformer()

__all__ = ["WordReplaceTransformer", "word_replace_transformer"]
