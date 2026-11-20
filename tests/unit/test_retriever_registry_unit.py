"""Unit tests for retriever plugin registry."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from abt.retrievers.registry import (
    all_registered_retriever_provider_names,
    resolve_retriever_provider,
    retriever_provider,
)

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


def test_retriever_provider_decorator_empty_name_raises() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        retriever_provider("")(object())


def test_resolve_web_search_builtin() -> None:
    prov = resolve_retriever_provider("web_search")
    assert prov is not None
    assert "web_search" in all_registered_retriever_provider_names()


def test_resolve_unknown_returns_none() -> None:
    assert resolve_retriever_provider("no_such_retriever_type_ever") is None


def test_project_provider_overrides_builtin(tmp_path: Path) -> None:
    prov_dir = tmp_path / "providers"
    prov_dir.mkdir()
    (prov_dir / "custom_web.py").write_text(
        """
from pathlib import Path
from typing import Any
from abt.retrievers.registry import retriever_provider

@retriever_provider("web_search")
class X:
    def retrieve(self, *, query: str, config: dict[str, Any], project_root: Path, credentials: dict[str, str]) -> str:
        return "from-project"
""",
        encoding="utf-8",
    )
    prov = resolve_retriever_provider("web_search", providers_dir=prov_dir)
    assert prov is not None
    impl = prov() if inspect.isclass(prov) else prov
    assert impl.retrieve(query="q", config={}, project_root=tmp_path, credentials={}) == "from-project"
