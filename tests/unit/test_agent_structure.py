"""Structural integrity tests for example project ``agent.md`` configuration."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.infra.io.path_resolution import resolve_package_root
from abt.infra.yaml.frontmatter import split_yaml_frontmatter
from abt.project import ProjectContext
from abt.skills import virtual_skill_path_to_disk

PROJECT_DIR = Path(__file__).resolve().parents[2] / "examples" / "hello-world"
CONFIG_DIR = PROJECT_DIR / "agents"
FEW_SHOTS_DIR = ProjectContext.from_root(PROJECT_DIR).few_shots_dir
PACKAGE_ROOT = resolve_package_root(None, PROJECT_DIR)
RUN_RESULTS_DIR = PROJECT_DIR / "target" / "run_results"

_KNOWN_AGENT_KEYS = frozenset(
    {
        "name",
        "type",
        "description",
        "model_id",
        "temperature",
        "mode",
        "tools",
        "skills",
        "few_shots",
        "tags",
        "subagents",
    }
)


def _rel_config(path: Path) -> str:
    return str(path.relative_to(CONFIG_DIR)).replace("\\", "/")


def _iter_agent_files() -> list[tuple[Path, dict, str]]:
    items: list[tuple[Path, dict, str]] = []
    for md_file in sorted(CONFIG_DIR.rglob("*.md")):
        split = split_yaml_frontmatter(md_file.read_text())
        if not split.yaml_ok:
            continue
        fm = split.data if isinstance(split.data, dict) else {}
        items.append((md_file, fm, split.remainder.strip()))
    return items


def _iter_agent_entries() -> list[tuple[str, Path, dict, str]]:
    entries = []
    for md_file, fm, body in _iter_agent_files():
        raw_name = fm.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
        else:
            name = md_file.stem
        entries.append((name, md_file, fm, body))
    return entries


_AGENT_ENTRIES = _iter_agent_entries()
_AGENT_IDS = [f"{_rel_config(e[1])}::{e[0]}" for e in _AGENT_ENTRIES]


@pytest.mark.parametrize("name,md_file,data,body", _AGENT_ENTRIES, ids=_AGENT_IDS)
def test_system_prompt_declared_in_markdown_body(name, md_file, data, body):
    assert isinstance(body, str) and body.strip(), (
        f"Agent '{name}' (from {_rel_config(md_file)}) must declare a non-empty prompt body"
    )


@pytest.mark.parametrize("name,md_file,data,body", _AGENT_ENTRIES, ids=_AGENT_IDS)
def test_tool_names_are_well_formed(name, md_file, data, body):
    del name, md_file, body
    for tool_name in data.get("tools") or []:
        assert isinstance(tool_name, str)
        assert tool_name.strip()


@pytest.mark.parametrize("name,md_file,data,body", _AGENT_ENTRIES, ids=_AGENT_IDS)
def test_few_shot_paths_exist(name, md_file, data, body):
    del body
    refs = data.get("few_shots")
    if not refs:
        return
    assert isinstance(refs, list)
    for i, rel in enumerate(refs):
        assert isinstance(rel, str), (
            f"Agent '{name}' ({_rel_config(md_file)}): few_shots[{i}] must be a string, got {type(rel).__name__}"
        )
        assert (FEW_SHOTS_DIR / rel).is_file()


@pytest.mark.parametrize("name,md_file,data,body", _AGENT_ENTRIES, ids=_AGENT_IDS)
def test_configured_skill_paths_are_valid(name, md_file, data, body):
    del name, md_file, body
    for raw in data.get("skills") or []:
        virt = raw if str(raw).startswith("/") else f"/{raw}"
        if virt.startswith("/workspace"):
            continue

        disk = virtual_skill_path_to_disk(
            virt,
            package_root=PACKAGE_ROOT,
            run_results_dir=RUN_RESULTS_DIR,
        )
        assert disk is not None
        assert disk.exists()
        is_leaf = disk.is_dir() and (disk / "SKILL.md").is_file()
        has_skill_subdirs = disk.is_dir() and any(
            child.is_dir() and (child / "SKILL.md").is_file() for child in disk.iterdir()
        )
        assert is_leaf or has_skill_subdirs


_AGENT_FILES = _iter_agent_files()
_AGENT_FILE_IDS = [_rel_config(f) for f, _, _ in _AGENT_FILES]


@pytest.mark.parametrize("md_file,data,body", _AGENT_FILES, ids=_AGENT_FILE_IDS)
def test_no_unknown_frontmatter_keys(md_file, data, body):
    del body
    keys = set(data.keys())
    unknown = keys - _KNOWN_AGENT_KEYS
    assert not unknown, f"{_rel_config(md_file)} has unknown frontmatter keys: {sorted(unknown)}"
