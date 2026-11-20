from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from abt.skills import vanilla_middleware as vsm
from abt.skills.vanilla_middleware import _make_read_skill_file_tool, _make_read_skill_tool, _scan_skill_descriptions


def test_scan_skill_descriptions_builds_summary_and_slug_map(tmp_path: Path) -> None:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()

    (alpha / "SKILL.md").write_text("---\nname: Alpha Skill\ndescription: Does alpha things.\n---\n\nAlpha body")
    (beta / "SKILL.md").write_text("---\nname: Beta Skill\n---\n\nBeta body")

    summary, slug_map = _scan_skill_descriptions([tmp_path])

    assert "## Available skills" in summary
    assert "Alpha Skill" in summary
    assert "Does alpha things." in summary
    assert "Beta Skill" in summary
    assert "Alpha Skill" in slug_map
    assert "Beta Skill" in slug_map
    assert "alpha" in slug_map  # directory name alias
    assert "beta" in slug_map  # directory name alias
    assert slug_map["Alpha Skill"] == alpha / "SKILL.md"


def test_scan_skill_descriptions_empty_roots_returns_empty() -> None:
    summary, slug_map = _scan_skill_descriptions([])
    assert summary == ""
    assert slug_map == {}


def test_read_skill_tool_returns_body_without_frontmatter(tmp_path: Path) -> None:
    skill_md = tmp_path / "SKILL.md"
    skill_md.write_text("---\nname: Test Skill\n---\n\nBody line")

    tool = _make_read_skill_tool({"test": skill_md})

    body = tool.invoke({"skill_slug": "test"})
    assert body == "Body line"


def test_read_skill_tool_unknown_slug_lists_known_values(tmp_path: Path) -> None:
    skill_md = tmp_path / "SKILL.md"
    skill_md.write_text("---\nname: Test Skill\n---\n\nBody line")

    tool = _make_read_skill_tool({"known": skill_md})

    msg = tool.invoke({"skill_slug": "missing"})
    assert "Unknown skill slug" in msg
    assert "known" in msg


def test_scan_skill_descriptions_raises_on_duplicate_slug_across_roots(tmp_path: Path) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    (root_a / "dup").mkdir(parents=True)
    (root_b / "dup").mkdir(parents=True)
    (root_a / "dup" / "SKILL.md").write_text("---\nname: same-name\n---\n\nA body")
    (root_b / "dup" / "SKILL.md").write_text("---\nname: same-name\n---\n\nB body")

    with pytest.raises(ValueError, match="Duplicate skill slug"):
        _scan_skill_descriptions([root_a, root_b])


class _DummySystemMessage:
    def __init__(self, content):
        self.content = content


class _DummyRequest:
    def __init__(self, *, system_message=None, tools=None):
        self.system_message = system_message
        self.tools = [] if tools is None else tools

    def override(self, *, system_message, tools=None):
        return _DummyRequest(system_message=system_message, tools=tools if tools is not None else self.tools)


def test_read_skill_file_returns_sibling_content(tmp_path: Path) -> None:
    skill_dir = tmp_path / "myskill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: myskill\n---\nBody")
    refs_dir = skill_dir / "references"
    refs_dir.mkdir()
    (refs_dir / "workflows.md").write_text("# Workflows\nStep 1")

    tool = _make_read_skill_file_tool({"myskill": skill_md})

    result = tool.invoke({"skill_slug": "myskill", "relative_path": "references/workflows.md"})
    assert result == "# Workflows\nStep 1"


def test_read_skill_file_rejects_path_traversal(tmp_path: Path) -> None:
    skill_dir = tmp_path / "myskill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: myskill\n---\nBody")
    (tmp_path / "secret.txt").write_text("secret")

    tool = _make_read_skill_file_tool({"myskill": skill_md})

    result = tool.invoke({"skill_slug": "myskill", "relative_path": "../secret.txt"})
    assert "Path escapes skill directory" in result


def test_read_skill_file_unknown_slug(tmp_path: Path) -> None:
    skill_md = tmp_path / "SKILL.md"
    skill_md.write_text("---\nname: x\n---\nBody")

    tool = _make_read_skill_file_tool({"known": skill_md})

    result = tool.invoke({"skill_slug": "missing", "relative_path": "foo.md"})
    assert "Unknown skill slug" in result


def test_read_skill_file_not_found(tmp_path: Path) -> None:
    skill_dir = tmp_path / "myskill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: myskill\n---\nBody")

    tool = _make_read_skill_file_tool({"myskill": skill_md})

    result = tool.invoke({"skill_slug": "myskill", "relative_path": "nonexistent.md"})
    assert "File not found" in result


@pytest.mark.asyncio
async def test_awrap_model_call_caches_scan_results(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "skills"
    root.mkdir()
    skill_md = root / "alpha" / "SKILL.md"
    skill_md.parent.mkdir()
    skill_md.write_text("---\nname: Alpha\n---\n\nAlpha body")

    middleware = vsm.AbtSkillsMiddleware(skill_roots=[root])
    # __post_init__ already scanned once; monkeypatch to track further rescans
    calls = {"count": 0}

    def fake_scan(skill_roots, allowed_skill_dirs):
        calls["count"] += 1
        return "## Available skills\n\n- **Alpha** (`alpha`)", {"alpha": skill_md}

    monkeypatch.setattr(vsm, "_scan_skill_descriptions", fake_scan)

    async def handler(req):
        return req

    req = _DummyRequest(system_message=_DummySystemMessage("base"), tools=[])
    # Same roots → no rescan
    await middleware.awrap_model_call(req, handler)
    await middleware.awrap_model_call(req, handler)

    assert calls["count"] == 0  # No rescan because roots unchanged


@pytest.mark.asyncio
async def test_awrap_model_call_rescans_when_roots_change(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root_a = tmp_path / "skills_a"
    root_b = tmp_path / "skills_b"
    root_a.mkdir()
    root_b.mkdir()
    skill_md_a = root_a / "alpha" / "SKILL.md"
    skill_md_b = root_b / "beta" / "SKILL.md"
    skill_md_a.parent.mkdir()
    skill_md_b.parent.mkdir()
    skill_md_a.write_text("---\nname: Alpha\n---\n\nAlpha body")
    skill_md_b.write_text("---\nname: Beta\n---\n\nBeta body")

    middleware = vsm.AbtSkillsMiddleware(skill_roots=[root_a])
    calls = {"count": 0}

    def fake_scan(skill_roots, allowed_skill_dirs):
        calls["count"] += 1
        if tuple(skill_roots) == (root_a,):
            return "A", {"alpha": skill_md_a}
        return "B", {"beta": skill_md_b}

    monkeypatch.setattr(vsm, "_scan_skill_descriptions", fake_scan)

    async def handler(req):
        return req

    req = _DummyRequest(system_message=_DummySystemMessage("base"), tools=[])
    await middleware.awrap_model_call(req, handler)  # roots unchanged → no rescan
    middleware.skill_roots = [root_b]
    await middleware.awrap_model_call(req, handler)  # roots changed → rescan

    assert calls["count"] == 1  # Only the root change triggered a rescan


def test_read_skill_file_not_found_lists_what_the_skill_ships(tmp_path: Path) -> None:
    """A missing file's error lists what the skill actually ships."""
    skill_dir = tmp_path / "myskill"
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: myskill\n---\nBody")
    (skill_dir / "references" / "roundrobin.md").write_text("x")

    tool = _make_read_skill_file_tool({"myskill": skill_dir / "SKILL.md"})

    result = tool.invoke({"skill_slug": "myskill", "relative_path": "references/workflows.md"})
    assert "File not found" in result
    assert "SKILL.md" in result
    assert "references/roundrobin.md" in result


def test_read_skill_file_listing_skips_dotfiles(tmp_path: Path) -> None:
    skill_dir = tmp_path / "myskill"
    (skill_dir / ".cache").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: myskill\n---\nBody")
    (skill_dir / ".cache" / "blob").write_text("x")
    (skill_dir / ".DS_Store").write_text("x")

    tool = _make_read_skill_file_tool({"myskill": skill_dir / "SKILL.md"})

    result = tool.invoke({"skill_slug": "myskill", "relative_path": "nope.md"})
    assert "SKILL.md" in result
    assert ".cache" not in result
    assert ".DS_Store" not in result


def test_read_skill_file_listing_is_capped(tmp_path: Path) -> None:
    from abt.skills.vanilla_middleware import _MAX_LISTED_SKILL_FILES

    skill_dir = tmp_path / "myskill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: myskill\n---\nBody")
    for i in range(_MAX_LISTED_SKILL_FILES + 10):
        (skill_dir / f"ref{i:03d}.md").write_text("x")

    tool = _make_read_skill_file_tool({"myskill": skill_dir / "SKILL.md"})

    result = tool.invoke({"skill_slug": "myskill", "relative_path": "nope.md"})
    assert "+11 more" in result  # 60 refs + SKILL.md, minus the 50 shown


def test_read_skill_file_listing_survives_an_unreadable_directory(tmp_path: Path) -> None:
    skill_dir = tmp_path / "myskill"
    skill_dir.mkdir()
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text("---\nname: myskill\n---\nBody")

    tool = _make_read_skill_file_tool({"myskill": skill_md})

    with patch.object(Path, "rglob", side_effect=OSError("boom")):
        result = tool.invoke({"skill_slug": "myskill", "relative_path": "nope.md"})
    assert "File not found" in result
