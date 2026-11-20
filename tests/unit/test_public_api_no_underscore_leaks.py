"""Regression: no public module may export underscore-prefixed names in ``__all__``.

Private submodules (names starting with ``_`` or residing in a ``_``-prefixed
package) are exempt, since they are already package-internal. A leaked
underscore name in ``__all__`` of a public module means we advertise a private
symbol as part of the public API — the fix is either to drop it from
``__all__`` or to rename the symbol (drop the leading underscore).
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "abt"


def _module_is_private(path: Path) -> bool:
    """A module is private when *any* path component up to the file starts with ``_``.

    ``__init__.py`` files inherit the privacy of their parent directory, so they
    are treated as public unless nested in a ``_foo/`` package.
    """
    rel_parts = path.relative_to(SRC).parts
    # Ignore the file name itself for __init__.py (package privacy comes from the directory).
    parts = rel_parts[:-1] if path.name == "__init__.py" else rel_parts
    for part in parts:
        stem = part.removesuffix(".py")
        if stem.startswith("_") and stem not in {"__init__", "__main__"}:
            return True
    return False


def _extract_all(tree: ast.Module) -> list[str] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            val = node.value
            if isinstance(val, ast.List | ast.Tuple | ast.Set):
                names: list[str] = []
                for elt in val.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        names.append(elt.value)
                return names
    return None


def test_public_modules_have_no_underscore_names_in_all() -> None:
    leaks: list[tuple[str, str]] = []
    for py in sorted(SRC.rglob("*.py")):
        if _module_is_private(py):
            continue
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        names = _extract_all(tree)
        if names is None:
            continue
        for name in names:
            if name.startswith("_"):
                leaks.append((str(py.relative_to(SRC.parent.parent)), name))

    assert not leaks, (
        "Underscore-prefixed names leaked into __all__ of a public module "
        "(drop the entry or rename the symbol):\n" + "\n".join(f"  {path}: {name}" for path, name in leaks)
    )
