"""CI guard: CLI/commands modules must not call click.echo directly."""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCAN_ROOTS = (
    _REPO_ROOT / "src" / "abt" / "cli",
    _REPO_ROOT / "src" / "abt" / "commands",
)
_ALLOWED_FILES = frozenset(
    {
        "cli/_ui.py",
        "cli/_reporter.py",
    }
)


def _iter_py_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*.py") if p.is_file())


def _has_raw_click_echo_call(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "echo"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "click"
        for node in ast.walk(tree)
    )


def test_cli_and_commands_avoid_raw_click_echo() -> None:
    violations: list[str] = []
    for root in _SCAN_ROOTS:
        rel_root = root.relative_to(_REPO_ROOT / "src" / "abt")
        for path in _iter_py_files(root):
            rel = (rel_root / path.relative_to(root)).as_posix()
            if rel in _ALLOWED_FILES:
                continue
            if _has_raw_click_echo_call(path):
                violations.append(rel)
    assert not violations, "Use abt.cli._ui instead of click.echo in:\n  " + "\n  ".join(violations)
