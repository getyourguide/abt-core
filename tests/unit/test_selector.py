from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts import compile_manifest
from abt.selector import (
    SelectedAgent,
    UnknownAgentError,
    resolve_selection,
    resolve_workflow_selection,
    select_from_manifest,
)


def _write_agent_md(
    root: Path,
    rel_file: str,
    *,
    name: str | None = None,
    description: str = "d",
    mode: str | None = None,
    tags: list[str] | None = None,
    body: str | None = None,
    fm_extra: dict | None = None,
) -> None:
    path = root / "agents" / rel_file
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"description": description}
    if name is not None:
        fm["name"] = name
    if mode is not None:
        fm["mode"] = mode
    if tags is not None:
        fm["tags"] = tags
    if fm_extra:
        fm.update(fm_extra)
    stem = name or path.stem
    body_text = body if body is not None else f"You are {stem}"
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body_text
    path.write_text(text)


def _build_dag(tmp_path: Path):
    _write_agent_md(tmp_path, "alpha.md")
    _write_agent_md(tmp_path, "beta.md", body="You are beta.", fm_extra={"subagents": ["alpha"]})
    _write_agent_md(tmp_path, "gamma.md", body="You are gamma.", fm_extra={"subagents": ["beta"]})
    _write_agent_md(tmp_path, "delta.md", body="You are delta.", fm_extra={"subagents": ["alpha"]})
    return compile_manifest(tmp_path)


def _build_supervisor_dag(tmp_path: Path):
    _write_agent_md(tmp_path, "sub_a.md")
    _write_agent_md(tmp_path, "sub_b.md")
    _write_agent_md(
        tmp_path,
        "supervisor.md",
        body="Supervisor.",
        fm_extra={"subagents": ["sub_a", "sub_b"]},
    )
    return compile_manifest(tmp_path)


# ---------------------------------------------------------------------------
# select_from_manifest / select_from_discovery —:
# ---------------------------------------------------------------------------


def test_select_bare_name(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    assert select_from_manifest(manifest, "gamma") == SelectedAgent("gamma")


def test_select_strips_whitespace(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    assert select_from_manifest(manifest, "  gamma  ") == SelectedAgent("gamma")


def test_select_unknown_agent_raises(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    with pytest.raises(ValueError, match="Unknown agent in selector"):
        select_from_manifest(manifest, "unknown")


def test_select_unknown_agent_suggests_the_closest_name_as_a_usage_error(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    with pytest.raises(UnknownAgentError, match=r"Did you mean 'gamma'\?") as exc:
        select_from_manifest(manifest, "gama")
    assert (exc.value.code, exc.value.exit_code) == ("E_CLI_USAGE", 2)


def test_select_leaf_agent_by_name(tmp_path: Path) -> None:
    manifest = _build_supervisor_dag(tmp_path)
    assert select_from_manifest(manifest, "sub_a") == SelectedAgent("sub_a")


def test_selector_logs_selection(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    manifest = _build_supervisor_dag(tmp_path)
    with caplog.at_level("INFO", logger="abt.selector"):
        select_from_manifest(manifest, "supervisor")
    assert "Selected agent 'supervisor'" in caplog.text


def test_select_tag_pattern_rejected_use_workflow(tmp_path: Path) -> None:
    _write_agent_md(tmp_path, "solo.md", name="solo", tags=["only"])
    manifest = compile_manifest(tmp_path)
    with pytest.raises(ValueError, match="not a valid `-s` value"):
        select_from_manifest(manifest, "tag:only")


def test_select_workflow_sigil_rejected_case_insensitively(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    with pytest.raises(ValueError, match="not a valid agent selector"):
        select_from_manifest(manifest, "WORKFLOW:flow")


def test_select_empty_raises(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    with pytest.raises(ValueError, match="Selector must be non-empty"):
        select_from_manifest(manifest, "   ")


# ---------------------------------------------------------------------------
# resolve_selection — selection model.
# ---------------------------------------------------------------------------


def test_resolve_selection_always_full_closure(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    assert resolve_selection(manifest, "gamma") == SelectedAgent("gamma")


def test_resolve_selection_strips_whitespace(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    assert resolve_selection(manifest, "  gamma  ") == SelectedAgent("gamma")


def test_resolve_selection_empty_name_raises(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    with pytest.raises(ValueError, match="An agent name is required"):
        resolve_selection(manifest, "")


def test_resolve_selection_unknown_agent_raises(tmp_path: Path) -> None:
    manifest = _build_dag(tmp_path)
    with pytest.raises(ValueError, match="Unknown agent 'nope'"):
        resolve_selection(manifest, "nope")


# ---------------------------------------------------------------------------
# resolve_selection / resolve_workflow_selection — command split:
# `abt run` = agent-only, `abt dispatch` = workflow-only.
# ---------------------------------------------------------------------------


def _build_dag_with_workflow(tmp_path: Path, *, workflow_name: str = "gamma_flow"):
    (tmp_path / "workflows").mkdir(exist_ok=True)
    (tmp_path / "workflows" / f"{workflow_name}.yaml").write_text("steps: [gamma]\n", encoding="utf-8")
    return _build_dag(tmp_path)


def test_resolve_selection_redirects_a_workflow_name_to_dispatch(tmp_path: Path) -> None:
    manifest = _build_dag_with_workflow(tmp_path)
    with pytest.raises(ValueError, match="'gamma_flow' is a workflow, not an agent.*abt dispatch -s gamma_flow"):
        resolve_selection(manifest, "gamma_flow")


def test_resolve_workflow_selection_returns_the_workflow(tmp_path: Path) -> None:
    manifest = _build_dag_with_workflow(tmp_path)
    workflow = resolve_workflow_selection(manifest, "gamma_flow")
    assert workflow.name == "gamma_flow"


def test_resolve_workflow_selection_redirects_an_agent_name_to_run(tmp_path: Path) -> None:
    manifest = _build_dag_with_workflow(tmp_path)
    with pytest.raises(ValueError, match="'gamma' is an agent, not a workflow.*abt run -s gamma"):
        resolve_workflow_selection(manifest, "gamma")


def test_resolve_workflow_selection_unknown_everywhere_raises(tmp_path: Path) -> None:
    manifest = _build_dag_with_workflow(tmp_path)
    with pytest.raises(ValueError, match="Unknown workflow 'nope'"):
        resolve_workflow_selection(manifest, "nope")


def test_resolve_workflow_selection_empty_name_raises(tmp_path: Path) -> None:
    manifest = _build_dag_with_workflow(tmp_path)
    with pytest.raises(ValueError, match="A workflow name is required"):
        resolve_workflow_selection(manifest, "")


# ---------------------------------------------------------------------------
# split_workflow_selector — F4: the sigil must mirror `tag:`'s case-insensitivity.
# ---------------------------------------------------------------------------


def test_split_workflow_selector_is_case_insensitive() -> None:
    from abt.selector import split_workflow_selector

    assert split_workflow_selector("workflow:flow") == "flow"
    assert split_workflow_selector("WORKFLOW:flow") == "flow"
    assert split_workflow_selector("Workflow:flow") == "flow"


def test_resolve_workflow_selection_prefers_workflow_on_a_same_name_collision(tmp_path: Path) -> None:
    """Names are unique only *within* each kind (design-reference.md, "Corrections from
    review") — when a name collides across kinds, dispatch prefers the workflow."""
    manifest = _build_dag_with_workflow(tmp_path, workflow_name="gamma")
    workflow = resolve_workflow_selection(manifest, "gamma")
    assert workflow.name == "gamma"
    # And the mirror: `abt run -s gamma` still runs the agent (resolve_selection never even
    # looks at manifest.workflows unless the agent lookup already failed).
    assert resolve_selection(manifest, "gamma") == SelectedAgent("gamma")
