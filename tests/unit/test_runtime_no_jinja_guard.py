"""Guard: Jinja rendering stays in compile/context; runtime must not call it."""

from __future__ import annotations

import re
from pathlib import Path

_ABT_PKG = Path(__file__).resolve().parents[2] / "src" / "abt"

_FORBIDDEN = (
    re.compile(r"from\s+jinja2\b"),
    re.compile(r"import\s+jinja2\b"),
    re.compile(r"\brender_prompt\b"),
    re.compile(r"\brender_prompt_context_only\b"),
)

# Implementation lives here; everything else under abt/ must stay free of Jinja entrypoints.
_ALLOWED_PREFIXES = ("context/",)
_ALLOWED_FILES = frozenset(
    {
        "artifacts/compile.py",
        "artifacts/compile_workflow/phase_context.py",
        "artifacts/context_workflow.py",
        "artifacts/workflow_wire.py",
        "runtime/agent_definitions.py",  # compile-time AST check — validates Jinja-free contract for .py agents
        "runtime/jinja_rendering.py",
        "sources/callable.py",
    }
)


def _iter_guarded_files() -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    for p in _ABT_PKG.rglob("*.py"):
        rel = p.relative_to(_ABT_PKG).as_posix()
        if rel.startswith(_ALLOWED_PREFIXES) or rel in _ALLOWED_FILES:
            continue
        out.append((rel, p))
    return out


def test_runtime_tree_avoids_jinja_rendering() -> None:
    violations: list[str] = []
    for rel, path in _iter_guarded_files():
        text = path.read_text(encoding="utf-8")
        for rx in _FORBIDDEN:
            if rx.search(text):
                violations.append(f"{rel}: forbidden pattern {rx.pattern!r}")
    assert not violations, (
        "Jinja imports and render_prompt* must not appear outside compile/context "
        "implementation files:\n" + "\n".join(violations)
    )
