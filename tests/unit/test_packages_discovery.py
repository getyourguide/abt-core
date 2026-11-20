"""Tests for ``abt.packages.discovery``."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.packages.discovery import (
    installed_package_roots,
    list_package_templates,
    package_context_directory,
    package_macro_directories,
    package_provider_directories,
    package_skills_root,
    package_tool_directories,
    packages_base_dir,
    parse_macros_dirs_env,
    provider_dirs_for_active_project,
    resolve_package_root_by_python_id,
    safe_template_stem,
)


def test_packages_base_dir_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ABT_PACKAGES_DIR", raising=False)
    assert packages_base_dir(tmp_path) == tmp_path.resolve() / ".abt_packages"


def test_packages_base_dir_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = tmp_path / "stable_store"
    monkeypatch.setenv("ABT_PACKAGES_DIR", str(store))
    # Independent of the project root — this is what lets `abt deps` output
    # survive a git-sync worktree rotation.
    assert packages_base_dir(tmp_path / "any" / "project") == store.resolve()


def test_installed_package_roots_reads_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = tmp_path / "store"
    (store / "pkg-a").mkdir(parents=True)
    monkeypatch.setenv("ABT_PACKAGES_DIR", str(store))
    # A project root with no local .abt_packages (a freshly-rotated worktree)
    # still resolves packages from the stable override.
    project = tmp_path / "worktree-with-no-local-packages"
    project.mkdir()
    assert [p.name for p in installed_package_roots(project)] == ["pkg-a"]


def test_installed_package_roots_empty(tmp_path: Path) -> None:
    assert installed_package_roots(tmp_path) == []


def test_installed_package_roots_sorts(tmp_path: Path) -> None:
    base = tmp_path / ".abt_packages"
    base.mkdir()
    (base / "zebra").mkdir()
    (base / "alpha").mkdir()
    names = [p.name for p in installed_package_roots(tmp_path)]
    assert names == ["alpha", "zebra"]


def test_resolve_package_root_by_python_id(tmp_path: Path) -> None:
    pkg = tmp_path / ".abt_packages" / "dir1"
    pkg.mkdir(parents=True)
    (pkg / "abt_package.yaml").write_text("name: my-cool-pkg\n", encoding="utf-8")
    got = resolve_package_root_by_python_id(tmp_path, "my_cool_pkg")
    assert got == pkg


def test_resolve_package_root_by_python_id_unknown(tmp_path: Path) -> None:
    assert resolve_package_root_by_python_id(tmp_path, "nope") is None


def test_package_resource_dirs(tmp_path: Path) -> None:
    p = tmp_path / ".abt_packages" / "p1"
    (p / "tools").mkdir(parents=True)
    (p / "macros").mkdir()
    (p / "providers").mkdir()
    assert package_tool_directories(tmp_path) == [p / "tools"]
    assert package_macro_directories(tmp_path) == [p / "macros"]
    assert package_provider_directories(tmp_path) == [p / "providers"]


def test_package_context_directory(tmp_path: Path) -> None:
    p = tmp_path / ".abt_packages" / "p1"
    ctx = p / "context"
    ctx.mkdir(parents=True)
    assert package_context_directory(tmp_path, p) == ctx
    assert package_context_directory(tmp_path, tmp_path / "nop") is None


def test_provider_dirs_for_active_project(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    prov = tmp_path / ".abt_packages" / "z" / "providers"
    prov.mkdir(parents=True)
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
    assert provider_dirs_for_active_project() == [prov]


def test_package_skills_root(tmp_path: Path) -> None:
    sr = tmp_path / ".abt_packages" / "x" / "skills"
    sr.mkdir(parents=True)
    assert package_skills_root(tmp_path, "x") == sr
    assert package_skills_root(tmp_path, "missing") is None


def test_package_skills_root_reads_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = tmp_path / "store"
    sr = store / "x" / "skills"
    sr.mkdir(parents=True)
    monkeypatch.setenv("ABT_PACKAGES_DIR", str(store))
    # A project root with no local .abt_packages still resolves package skills
    # from the stable override — see abt.skills.paths for the /.packages/ mapping.
    project = tmp_path / "rotated-worktree"
    project.mkdir()
    assert package_skills_root(project, "x") == sr


def test_list_package_templates(tmp_path: Path) -> None:
    tpl = tmp_path / ".abt_packages" / "tp" / "templates" / "boss"
    tpl.mkdir(parents=True)
    (tmp_path / ".abt_packages" / "tp" / "abt_package.yaml").write_text("name: demo\n", encoding="utf-8")
    (tpl / "agent.md").write_text("---\nname: boss\n---\n", encoding="utf-8")
    rows = list_package_templates(tmp_path)
    assert rows == [("demo", "boss", tpl / "agent.md")]


def test_parse_macros_dirs_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setenv("ABT_MACROS_DIRS", f"{a}:{b}")
    got = parse_macros_dirs_env()
    assert got[0] == a.resolve()
    assert got[1] == b.resolve()


def test_parse_macros_dirs_env_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_MACROS_DIRS", raising=False)
    assert parse_macros_dirs_env() == []


def test_safe_template_stem_ok() -> None:
    assert safe_template_stem("supervisor") == "supervisor"


def test_safe_template_stem_rejects_bad() -> None:
    with pytest.raises(ValueError, match="Invalid template name"):
        safe_template_stem("../x")
