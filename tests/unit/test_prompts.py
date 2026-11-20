"""Prompt discovery and ``resolve_user_prompt_argument``."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import ManifestMetadata, WritableManifest, resolve_user_prompt_argument
from abt.artifacts.models import PromptResource
from abt.artifacts.prompts import discover_prompt_markdown_files, expand_prompt_entry_to_text
from abt.context import VarCallable
from abt.exceptions import ManifestError


def test_resolve_user_prompt_argument_passes_through_without_prompt_catalog() -> None:
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="u",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )
    assert resolve_user_prompt_argument("anything", m) == "anything"
    assert resolve_user_prompt_argument("", m) == ""


def test_resolve_user_prompt_argument_no_var_callable_leaves_var_unrendered() -> None:
    """Without var_callable (unset), a literal override with var() passes through
    untouched — matches the historical behavior for any caller that doesn't opt in."""
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0", generated_at="2026-01-01T00:00:00+00:00", invocation_id="u", project_name="p"
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )
    assert resolve_user_prompt_argument("Page ID: {{ var('x') }}", m) == "Page ID: {{ var('x') }}"


def test_resolve_user_prompt_argument_renders_var_in_literal_override() -> None:
    """Regression for GH issue in the ``abt run -p`` path: a literal
    override (no matching prompts/*.md entry) containing var() must render, not
    reach the model as raw Jinja text."""
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0", generated_at="2026-01-01T00:00:00+00:00", invocation_id="u", project_name="p"
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )
    resolved = resolve_user_prompt_argument(
        "Page ID: {{ var('page_id') }}",
        m,
        var_callable=VarCallable({"page_id": "42"}),
    )
    assert resolved == "Page ID: 42"


def test_discover_prompt_markdown_nested_paths(tmp_path: Path) -> None:
    """Nesting a prompt into a subdirectory doesn't change its name — same as ``agents/``."""
    pdir = tmp_path / "prompts"
    (pdir / "nested" / "deep").mkdir(parents=True)
    (pdir / "nested" / "deep" / "task.md").write_text("deep body\n", encoding="utf-8")
    (pdir / "flat.md").write_text("flat\n", encoding="utf-8")
    found = discover_prompt_markdown_files(pdir, project_name="proj", project_root=tmp_path)
    assert set(found) == {"task", "flat"}
    assert found["task"].content.strip() == "deep body"
    assert found["task"].source_path == "prompts/nested/deep/task.md"


def test_a_bom_prefixed_prompt_keeps_its_name_and_drops_its_frontmatter(tmp_path: Path) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "raw.md").write_bytes(b"\xef\xbb\xbf---\nname: friendly\n---\nBody text\n")

    found = discover_prompt_markdown_files(prompts, project_name="proj", project_root=tmp_path)

    assert list(found) == ["friendly"]
    assert found["friendly"].content.strip() == "Body text"


def test_expand_prompt_entry_basename_unique(tmp_path: Path) -> None:
    pdir = tmp_path / "prompts"
    (pdir / "a").mkdir(parents=True)
    (pdir / "b").mkdir(parents=True)
    (pdir / "a" / "x.md").write_text("from a/x\n", encoding="utf-8")
    (pdir / "b" / "y.md").write_text("from b/y\n", encoding="utf-8")
    prompts = discover_prompt_markdown_files(pdir, project_name="p", project_root=tmp_path)
    assert expand_prompt_entry_to_text("x", prompts).strip() == "from a/x"
    assert expand_prompt_entry_to_text("no such thing", prompts) == "no such thing"


def test_expand_prompt_entry_path_reference_returns_literal(tmp_path: Path) -> None:
    pdir = tmp_path / "prompts"
    (pdir / "a").mkdir(parents=True)
    (pdir / "a" / "x.md").write_text("from a/x\n", encoding="utf-8")
    prompts = discover_prompt_markdown_files(pdir, project_name="p", project_root=tmp_path)
    assert expand_prompt_entry_to_text("a/x", prompts) == "a/x"


def test_discover_prompt_markdown_duplicate_basename_raises(tmp_path: Path) -> None:
    """Two files under different directories that stem to the same name collide,
    same as two ``agents/`` files sharing a stem — no silent ambiguity."""
    pdir = tmp_path / "prompts"
    (pdir / "a").mkdir(parents=True)
    (pdir / "b").mkdir(parents=True)
    (pdir / "a" / "dup.md").write_text("a\n", encoding="utf-8")
    (pdir / "b" / "dup.md").write_text("b\n", encoding="utf-8")
    with pytest.raises(ManifestError) as exc_info:
        discover_prompt_markdown_files(pdir, project_name="p", project_root=tmp_path)
    assert exc_info.value.code == "E_DUPLICATE_RESOURCE"


def test_resolve_user_prompt_argument_basename_fallback() -> None:
    pr = PromptResource(
        unique_id="prompt.p.x",
        name="dir/leaf",
        source_path="prompts/dir/leaf.md",
        content="BODY",
        compiled_content="BODY",
    )
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="u",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        prompts={"dir/leaf": pr},
    )
    assert resolve_user_prompt_argument("leaf", m) == "BODY"
    assert resolve_user_prompt_argument("dir/leaf", m) == "dir/leaf"


def test_discover_prompt_markdown_no_frontmatter_uses_stem(tmp_path: Path) -> None:
    """Without frontmatter, the name is still just the file stem, not the full relative
    path — a nested prompt behaves exactly like a nested agent."""
    pdir = tmp_path / "prompts"
    (pdir / "jira").mkdir(parents=True)
    (pdir / "jira" / "assign_team.md").write_text("Assign the ticket to a team.\n", encoding="utf-8")
    found = discover_prompt_markdown_files(pdir, project_name="proj", project_root=tmp_path)
    assert set(found) == {"assign_team"}
    assert found["assign_team"].source_path == "prompts/jira/assign_team.md"


def test_discover_prompt_markdown_explicit_name_overrides_stem(tmp_path: Path) -> None:
    """An explicit ``name:`` in frontmatter overrides the stem — same pattern as
    agents/sources/exposures — for when the filename itself isn't the desired name."""
    pdir = tmp_path / "prompts"
    (pdir / "jira").mkdir(parents=True)
    (pdir / "jira" / "assign_team.md").write_text(
        "---\nname: triage_and_assign\n---\nAssign the ticket to a team.\n",
        encoding="utf-8",
    )
    found = discover_prompt_markdown_files(pdir, project_name="proj", project_root=tmp_path)
    assert set(found) == {"triage_and_assign"}
    assert found["triage_and_assign"].content.strip() == "Assign the ticket to a team."
    assert found["triage_and_assign"].source_path == "prompts/jira/assign_team.md"


def test_discover_prompt_markdown_non_string_name_is_coerced(tmp_path: Path) -> None:
    """A non-string YAML scalar (e.g. ``name: 123``) is coerced like agent frontmatter
    does, rather than silently ignored (would otherwise fall back to the stem)."""
    pdir = tmp_path / "prompts"
    (pdir / "jira").mkdir(parents=True)
    (pdir / "jira" / "assign_team.md").write_text(
        "---\nname: 123\n---\nAssign the ticket to a team.\n",
        encoding="utf-8",
    )
    found = discover_prompt_markdown_files(pdir, project_name="proj", project_root=tmp_path)
    assert set(found) == {"123"}


def test_discover_prompt_markdown_duplicate_explicit_name_raises(tmp_path: Path) -> None:
    pdir = tmp_path / "prompts"
    (pdir / "a").mkdir(parents=True)
    (pdir / "b").mkdir(parents=True)
    (pdir / "a" / "x.md").write_text("---\nname: shared\n---\nfrom a\n", encoding="utf-8")
    (pdir / "b" / "y.md").write_text("---\nname: shared\n---\nfrom b\n", encoding="utf-8")
    with pytest.raises(ManifestError) as exc_info:
        discover_prompt_markdown_files(pdir, project_name="proj", project_root=tmp_path)
    assert exc_info.value.code == "E_DUPLICATE_RESOURCE"


def test_resolve_user_prompt_argument_leaves_upstream_and_source_calls_unresolved() -> None:
    """A named prompt's ``{{ upstream(...) }}``/``{{ source(...) }}`` calls resolve only once
    a real predecessor workflow node has run (see `abt.core.compose.render_upstream_refs`) —
    `abt run -p` has no workflow context, so both are returned as literal text."""
    pr = PromptResource(
        unique_id="prompt.p.incident",
        name="incident",
        source_path="prompts/incident.md",
        content="Body {{ source('slack_thread') }} {{ upstream('other_agent') }}",
        compiled_content="Body {{ source('slack_thread') }} {{ upstream('other_agent') }}",
    )
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="u",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        prompts={"incident": pr},
    )
    assert (
        resolve_user_prompt_argument("incident", m) == "Body {{ source('slack_thread') }} {{ upstream('other_agent') }}"
    )
