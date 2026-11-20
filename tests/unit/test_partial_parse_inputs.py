"""Partial-parse cache invalidates on every compile input, not just ``paths:`` dirs (#1)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from abt.artifacts import compile_manifest

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_BODY = "---\ndescription: d\ntemperature: \"{{ env_var('ABT_PP_TEST_TEMP', '0.1') }}\"\n---\n\nmodel={{ var('m') }}\n"


def _project(root: Path) -> Path:
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "alpha.md").write_text(_BODY, encoding="utf-8")
    (root / "abt.yaml").write_text("name: pp\n", encoding="utf-8")
    (root / "vars.yaml").write_text("m: one\n", encoding="utf-8")
    return root


def _compile(root: Path) -> str:
    return compile_manifest(root, use_partial_parse=True).metadata.invocation_id


def test_unchanged_project_is_a_cache_hit(tmp_path: Path) -> None:
    root = _project(tmp_path)
    assert _compile(root) == _compile(root)


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda r: (r / "vars.yaml").write_text("m: two\n"), id="vars.yaml"),
        pytest.param(lambda r: (r / "abt.yaml").write_text("name: pp2\n", encoding="utf-8"), id="abt.yaml"),
        pytest.param(lambda r: _write(r / "middlewares" / "mine.py", "X = 1\n"), id="middlewares"),
        pytest.param(
            lambda r: _write(r / ".abt_packages" / "pkg" / "context" / "notes.md", "hi\n"), id="package-context"
        ),
        pytest.param(
            lambda r: _write(r / "external" / "vendor" / ".claude" / "skills" / "s" / "SKILL.md", "x\n"),
            id="external-skills",
        ),
    ],
)
def test_input_change_is_a_cache_miss(tmp_path: Path, mutate: Callable[[Path], object]) -> None:
    root = _project(tmp_path)
    first = _compile(root)
    mutate(root)
    assert _compile(root) != first


def test_env_var_read_at_compile_change_is_a_cache_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path)
    monkeypatch.setenv("ABT_PP_TEST_TEMP", "0.2")
    first = compile_manifest(root, use_partial_parse=True)
    assert first.metadata.env_vars == ["ABT_PP_TEST_TEMP"]
    assert _compile(root) == first.metadata.invocation_id
    monkeypatch.setenv("ABT_PP_TEST_TEMP", "0.7")
    second = compile_manifest(root, use_partial_parse=True)
    assert second.metadata.invocation_id != first.metadata.invocation_id
    assert second.agents["alpha"].temperature == 0.7


def test_cache_revision_change_is_a_cache_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A manifest cached by code that wrote different content (an MCP url with its credential) is never served."""
    from abt.artifacts import partial_parse

    root = _project(tmp_path)
    first = _compile(root)
    assert _compile(root) == first
    monkeypatch.setattr(partial_parse, "_CACHE_REVISION", "next")
    assert _compile(root) != first


def test_unrelated_env_change_keeps_the_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path)
    first = _compile(root)
    monkeypatch.setenv("ABT_PP_SOMETHING_ELSE", "x")
    assert _compile(root) == first


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_mcp_json_env_var_unset_is_a_cache_miss(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``mcps/*.json`` resolve ``env_var()`` outside Jinja; those reads are compile inputs too —
    unsetting the token must recompile (and warn like a fresh compile), not reuse the cache."""
    root = _project(tmp_path)
    (root / "agents" / "alpha.md").write_text("---\ndescription: d\ntools: [mc__search]\n---\n\nhi\n")
    _write(
        root / "mcps" / "mc.json",
        '{"type": "http", "url": "https://example.invalid/mcp",'
        ' "headers": {"Authorization": "Bearer {{ env_var(\'ABT_PP_TEST_MCP_TOKEN\') }}"}}',
    )
    monkeypatch.setenv("ABT_PP_TEST_MCP_TOKEN", "x")
    first = compile_manifest(root, use_partial_parse=True, live=False)
    assert "ABT_PP_TEST_MCP_TOKEN" in first.metadata.env_vars
    monkeypatch.delenv("ABT_PP_TEST_MCP_TOKEN")
    second = compile_manifest(root, use_partial_parse=True, live=False)
    assert second.metadata.invocation_id != first.metadata.invocation_id
