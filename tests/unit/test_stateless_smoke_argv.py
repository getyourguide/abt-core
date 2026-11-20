"""``tests/fixtures/stress_project/stateless_strict_smoke.py`` is documented in contributing.md but no test runs it
(its CLI step calls a real model), so its argv lists are checked statically here."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from abt.runner.cli_args import parse_runner_cli_args

pytestmark = pytest.mark.usefixtures("abt_project_dirs")

_PROJECT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"
_SCRIPT = _PROJECT / "stateless_strict_smoke.py"


def _strings(node: ast.List) -> list[str]:
    return [elt.value if isinstance(elt, ast.Constant) else "placeholder" for elt in node.elts]


def _tree() -> ast.Module:
    return ast.parse(_SCRIPT.read_text(encoding="utf-8"))


def test_stateless_smoke_runner_argvs_parse() -> None:
    argvs = [
        _strings(node.args[0])
        for node in ast.walk(_tree())
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "invoke"
        and node.args
        and isinstance(node.args[0], ast.List)
    ]
    assert len(argvs) >= 4, f"expected compile, run and dispatch invocations, found {argvs!r}"
    for argv in argvs:
        parse_runner_cli_args(argv, {})


def test_stateless_smoke_dispatches_declared_workflows() -> None:
    """``abt dispatch -s`` takes a workflow name only; an agent name fails at selection time."""
    selected = [
        argv[argv.index("-s") + 1]
        for argv in (_strings(node) for node in ast.walk(_tree()) if isinstance(node, ast.List))
        if "dispatch" in argv and "-s" in argv
    ]
    assert len(selected) >= 3, f"expected the runner and both CLI dispatches, found {selected!r}"
    for name in selected:
        assert (_PROJECT / "workflows" / f"{name}.yaml").is_file(), f"{name!r} is not a workflow"
