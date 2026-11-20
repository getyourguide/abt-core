"""Unit tests for ``abt.commands.list.resolve_tag_entrypoints`` — tag-grouped dispatch."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from abt.commands.list import resolve_tag_entrypoints


@dataclass
class _FakeWorkflow:
    trigger: object | None = None
    tags: tuple[str, ...] = field(default_factory=tuple)


def _manifest(**workflows: _FakeWorkflow) -> SimpleNamespace:
    return SimpleNamespace(workflows=workflows)


class TestResolveTagEntrypoints:
    def test_matches_entrypoint_workflows_with_tag(self) -> None:
        manifest = _manifest(
            triaged=_FakeWorkflow(trigger=object(), tags=("support",)),
            other_entry=_FakeWorkflow(trigger=object(), tags=("infra",)),
            plain_workflow=_FakeWorkflow(trigger=None, tags=("support",)),
        )
        assert resolve_tag_entrypoints(manifest, "support") == ["triaged"]

    def test_multiple_matches_sorted(self) -> None:
        manifest = _manifest(
            zeta=_FakeWorkflow(trigger=object(), tags=("support",)),
            alpha=_FakeWorkflow(trigger=object(), tags=("support",)),
        )
        assert resolve_tag_entrypoints(manifest, "support") == ["alpha", "zeta"]

    def test_non_entrypoint_workflow_with_tag_is_excluded(self) -> None:
        """A tagged workflow with no trigger: is not a 'group' target — only entrypoints are."""
        manifest = _manifest(no_trigger=_FakeWorkflow(trigger=None, tags=("support",)))
        with pytest.raises(ValueError, match="No entrypoint workflows"):
            resolve_tag_entrypoints(manifest, "support")

    def test_unknown_tag_lists_known_entrypoint_tags(self) -> None:
        manifest = _manifest(
            triaged=_FakeWorkflow(trigger=object(), tags=("support", "prod")),
        )
        with pytest.raises(ValueError, match=r"support") as exc_info:
            resolve_tag_entrypoints(manifest, "nonexistent")
        assert "prod" in str(exc_info.value)

    def test_empty_tag_raises(self) -> None:
        manifest = _manifest()
        with pytest.raises(ValueError, match="non-empty tag"):
            resolve_tag_entrypoints(manifest, "")
