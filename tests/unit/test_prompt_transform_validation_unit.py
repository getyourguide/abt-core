"""Compile-time validation for ``prompt_transform`` chains on standalone retriever resources."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.exceptions import ManifestError
from abt.retrievers.discovery import discover_retrievers


def _discover_one(tmp_path: Path, **retriever_fields: object) -> object:
    retrievers_dir = tmp_path / "retrievers"
    retrievers_dir.mkdir(parents=True, exist_ok=True)
    body = {"name": "r", "type": "web_search", **retriever_fields}
    (retrievers_dir / "r.yaml").write_text(yaml.safe_dump(body), encoding="utf-8")
    resources = discover_retrievers(retrievers_dir, project_name="p", project_root=tmp_path)
    return resources["r"]


def test_multi_query_not_last_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="multi_query must be the last"):
        _discover_one(tmp_path, prompt_transform=["multi_query", "step_back"])


def test_multi_query_not_last_suggests_dynamic_swap(tmp_path: Path) -> None:
    """Error message should reflect the actual chain, not hard-coded examples."""
    with pytest.raises(ManifestError, match=r"llm_rewrite.*multi_query"):
        _discover_one(tmp_path, prompt_transform=["multi_query", "llm_rewrite"])


def test_duplicate_strategy_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="duplicate"):
        _discover_one(tmp_path, prompt_transform=["llm_rewrite", "llm_rewrite"])


def test_duplicate_multi_query_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="duplicate"):
        _discover_one(tmp_path, prompt_transform=["multi_query", "multi_query"])


def test_chain_too_long_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="more than 2 steps"):
        _discover_one(tmp_path, prompt_transform=["step_back", "llm_rewrite", "multi_query"])


def test_unknown_strategy_rejected_at_compile(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="unknown prompt_transform"):
        _discover_one(tmp_path, prompt_transform="nonexistent_strategy_xyz")


def test_valid_single_strategies_accepted(tmp_path: Path) -> None:
    for name in ("llm_rewrite", "multi_query", "hyde", "step_back"):
        r = _discover_one(tmp_path, prompt_transform=name)
        assert r.prompt_transform == (name,)


@pytest.mark.parametrize(
    "chain",
    [
        ["step_back", "multi_query"],
        ["llm_rewrite", "multi_query"],
        ["hyde", "multi_query"],
        ["step_back", "llm_rewrite"],
        ["llm_rewrite", "hyde"],
        ["step_back", "hyde"],
    ],
)
def test_valid_pairs_accepted(tmp_path: Path, chain: list[str]) -> None:
    r = _discover_one(tmp_path, prompt_transform=chain)
    assert r.prompt_transform == tuple(chain)


def test_none_and_omit_accepted(tmp_path: Path) -> None:
    r1 = _discover_one(tmp_path, prompt_transform=None)
    assert r1.prompt_transform == ()

    r2 = _discover_one(tmp_path)
    assert r2.prompt_transform == ()
