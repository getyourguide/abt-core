from __future__ import annotations

import os
from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.context.resolver import ContextRef
from abt.selector import SelectedAgent, select_from_manifest

SELECTOR_SMOKE_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "selector_project"


@pytest.fixture(autouse=True)
def _mock_external_context_for_selector_smoke(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid network when compiling ctx_external; ``@pytest.mark.external_live`` opts out."""
    if request.node.get_closest_marker("external_live"):
        return
    import abt.context.resolver as resolver_mod

    real_resolve = resolver_mod.resolve_context_content

    def _wrap(ref: ContextRef, project_root: Path, **kwargs: object) -> str:
        if ref.provider in ("confluence", "s3", "github"):
            return f"# mocked {ref.provider} body for {ref.name}\nstub\n"
        return real_resolve(ref, project_root, **kwargs)

    monkeypatch.setattr(resolver_mod, "resolve_context_content", _wrap)


@pytest.mark.integration
def test_selector_smoke_project_upstream_only() -> None:
    """A plain name selects that agent plus its full upstream delegation closure."""
    root = SELECTOR_SMOKE_ROOT

    manifest = compile_manifest(root)

    assert select_from_manifest(manifest, "alpha") == SelectedAgent("alpha")
    with pytest.raises(ValueError, match="not a valid `-s` value"):
        select_from_manifest(manifest, "tag:chain")
    with pytest.raises(ValueError, match="not a valid `-s` value"):
        select_from_manifest(manifest, "tag:leaf")


@pytest.mark.integration
def test_selector_smoke_tag_selectors_rejected() -> None:
    """`tag:...` is not a valid `-s` value."""
    root = SELECTOR_SMOKE_ROOT
    manifest = compile_manifest(root)

    for sel in (
        "tag:partial_dag",
        "tag:*_t",
        "tag:shared",
        "tag:partial_*",
        "tag:disjoint_pair",
        "tag:fork_sibling",
    ):
        with pytest.raises(ValueError, match="not a valid `-s` value"):
            select_from_manifest(manifest, sel)

    with pytest.raises(ValueError, match="not a valid `-s` value"):
        select_from_manifest(manifest, "tag:definitely_missing_tag_xyz")


@pytest.mark.integration
def test_selector_smoke_ctx_external_in_manifest() -> None:
    """ctx_external agent pulls two external contexts (mocked unless ABT_LIVE_EXTERNAL_CONTEXT=1)."""
    manifest = compile_manifest(SELECTOR_SMOKE_ROOT)
    names = {c.name for c in manifest.contexts}
    assert "incident_wiki" in names
    assert "airflow_vars_json" in names
    assert "ctx_external" in manifest.agents
    sp = manifest.agents["ctx_external"].system_prompt
    assert "incident_wiki" in sp
    assert "airflow_vars_json" in sp


@pytest.mark.integration
@pytest.mark.external_live
def test_selector_smoke_live_external_context_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real Confluence + S3 (+ GitHub if referenced) fetch for ctx_external (opt-in)."""
    if os.environ.get("ABT_LIVE_EXTERNAL_CONTEXT") != "1":
        pytest.skip("Set ABT_LIVE_EXTERNAL_CONTEXT=1 and configure Confluence + AWS for live fetch")
    monkeypatch.delenv("ABT_MOCK_EXTERNAL_CONTEXT", raising=False)
    manifest = compile_manifest(SELECTOR_SMOKE_ROOT)
    by_name = {c.name: c for c in manifest.contexts}
    assert "incident_wiki" in by_name
    assert len(by_name["incident_wiki"].content.strip()) > 50
    assert "airflow_vars_json" in by_name
    assert len(by_name["airflow_vars_json"].content.strip()) > 10
