"""Unit tests for :mod:`abt.runner.preparation` agent dispatch / test prep edge cases."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.exceptions import RuntimeExecutionError
from abt.runner.cli_args import RunnerInvokeOptions, parse_runner_cli_args
from abt.runner.preparation import _sync_prepare_dispatch, _sync_prepare_test
from abt.workflows import WorkflowResource
from abt.workflows.schema import PlainEdge

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _agent(name: str) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.p.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="You are helpful.",
    )


def _minimal_manifest(agent_names: tuple[str, ...] = ("solo",)) -> WritableManifest:
    agents = {n: _agent(n) for n in agent_names}
    parent_map = {n: [] for n in agent_names}
    child_map = {n: [] for n in agent_names}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="uuid",
            project_name="p",
        ),
        agents=agents,
        parent_map=parent_map,
        child_map=child_map,
        skills=[],
        mcps=[],
    )


def test_sync_prepare_dispatch_unknown_everywhere(tmp_path: Path) -> None:
    """``abt dispatch`` is workflow-only — a name that's neither a declared workflow
    nor a known agent raises "unknown workflow", not "unknown agent"."""
    root_s = str(tmp_path)
    opts = parse_runner_cli_args(
        ["dispatch", "-s", "ghost", "--project-root", root_s],
        {},
    )
    m = _minimal_manifest(("real",))

    @contextmanager
    def fake_bootstrap(**_kwargs: object):
        boot = MagicMock()
        boot.manifest = m
        boot.root = tmp_path
        boot.merged_template_vars = {"k": "v"}
        boot.project_ctx = MagicMock(providers_dir=tmp_path / "providers")
        yield boot

    with patch("abt.runner.stateless_prep.bootstrap_project", fake_bootstrap):
        with pytest.raises(ValueError, match="Unknown workflow 'ghost'"):
            _sync_prepare_dispatch(opts, manifest_override=None)


def test_sync_prepare_dispatch_rejects_a_bare_agent_name(tmp_path: Path) -> None:
    """``abt dispatch`` rejects an agent name and points to ``abt run``."""
    root_s = str(tmp_path)
    opts = parse_runner_cli_args(
        ["dispatch", "-s", "real", "-p", " override me ", "--project-root", root_s],
        {},
    )
    m = _minimal_manifest(("real",))

    @contextmanager
    def fake_bootstrap(**_kwargs: object):
        boot = MagicMock()
        boot.manifest = m
        boot.root = tmp_path
        boot.merged_template_vars = {"k": "v"}
        boot.project_ctx = MagicMock(providers_dir=tmp_path / "providers")
        yield boot

    with patch("abt.runner.stateless_prep.bootstrap_project", fake_bootstrap):
        with pytest.raises(ValueError, match="'real' is an agent, not a workflow.*abt run -s real"):
            _sync_prepare_dispatch(opts, manifest_override=None)


def test_sync_prepare_dispatch_prompt_override(tmp_path: Path) -> None:
    """``prompt_override`` still flows through for a real workflow dispatch."""
    (tmp_path / "workflows").mkdir(exist_ok=True)
    (tmp_path / "workflows" / "flow.yaml").write_text("steps: [real]\n", encoding="utf-8")
    root_s = str(tmp_path)
    opts = parse_runner_cli_args(
        ["dispatch", "-s", "flow", "-p", " override me ", "--project-root", root_s],
        {},
    )
    m = _minimal_manifest(("real",))
    m.workflows["flow"] = WorkflowResource(
        unique_id="workflow.p.flow",
        name="flow",
        edges=(PlainEdge(source="START", target="real"), PlainEdge(source="real", target="END")),
        source_path="workflows/flow.yaml",
    )

    @contextmanager
    def fake_bootstrap(**_kwargs: object):
        boot = MagicMock()
        boot.manifest = m
        boot.root = tmp_path
        boot.merged_template_vars = {"k": "v"}
        boot.project_ctx = MagicMock(providers_dir=tmp_path / "providers")
        yield boot

    with patch("abt.runner.stateless_prep.bootstrap_project", fake_bootstrap):
        prep = _sync_prepare_dispatch(opts, manifest_override=None)
    assert prep.workflow_name == "flow"
    assert prep.prompt_override == "override me"
    assert prep.merged_template_vars == {"k": "v"}


def test_sync_prepare_dispatch_scopes_the_compile_to_the_workflow(tmp_path: Path) -> None:
    """A ``workflows/*.yaml`` name is not an agent name, but it IS a valid compile selector now
    under the explicit ``workflow:`` sigil: dispatch threads it down so
    MCP/credential validation is scoped to the workflow's own agents instead of every source
    registered in the project. The sigil (never a bare name) is what keeps ``abt run -s <name>``
    on the agent when a workflow shares that name."""
    (tmp_path / "workflows").mkdir(exist_ok=True)
    (tmp_path / "workflows" / "flow.yaml").write_text("steps: [real]\n", encoding="utf-8")
    opts = parse_runner_cli_args(["dispatch", "-s", "flow", "--project-root", str(tmp_path)], {})
    m = _minimal_manifest(("real",))
    m.workflows["flow"] = WorkflowResource(
        unique_id="workflow.p.flow",
        name="flow",
        edges=(PlainEdge(source="START", target="real"), PlainEdge(source="real", target="END")),
        source_path="workflows/flow.yaml",
    )
    seen: dict[str, object] = {}

    @contextmanager
    def fake_bootstrap(**kwargs: object):
        seen.update(kwargs)
        boot = MagicMock()
        boot.manifest = m
        boot.root = tmp_path
        boot.merged_template_vars = {}
        boot.project_ctx = MagicMock(providers_dir=None)
        yield boot

    with patch("abt.runner.stateless_prep.bootstrap_project", fake_bootstrap):
        prep = _sync_prepare_dispatch(opts, manifest_override=None)
    assert prep.workflow_name == "flow"
    assert seen["compile_selector"] == "workflow:flow"


def test_sync_prepare_dispatch_does_not_write_the_shared_manifest(tmp_path: Path) -> None:
    """Dispatch compiles a workflow-scoped manifest for MCP/credential scoping,
    but must not publish that narrowed view over the project's shared `target/manifest.json` —
    `abt publish` and `abt docs serve` read that file without recompiling."""
    (tmp_path / "workflows").mkdir(exist_ok=True)
    (tmp_path / "workflows" / "flow.yaml").write_text("steps: [real]\n", encoding="utf-8")
    opts = parse_runner_cli_args(["dispatch", "-s", "flow", "--project-root", str(tmp_path)], {})
    m = _minimal_manifest(("real",))
    m.workflows["flow"] = WorkflowResource(
        unique_id="workflow.p.flow",
        name="flow",
        edges=(PlainEdge(source="START", target="real"), PlainEdge(source="real", target="END")),
        source_path="workflows/flow.yaml",
    )
    seen: dict[str, object] = {}

    @contextmanager
    def fake_bootstrap(**kwargs: object):
        seen.update(kwargs)
        boot = MagicMock()
        boot.manifest = m
        boot.root = tmp_path
        boot.merged_template_vars = {}
        boot.project_ctx = MagicMock(providers_dir=None)
        yield boot

    with patch("abt.runner.stateless_prep.bootstrap_project", fake_bootstrap):
        prep = _sync_prepare_dispatch(opts, manifest_override=None)

    assert prep.workflow_name == "flow"
    assert seen["compile_selector"] == "workflow:flow"
    assert seen["write_manifest_artifact"] is False


def test_sync_prepare_test_unknown_agent(tmp_path: Path) -> None:
    root_s = str(tmp_path)
    opts = parse_runner_cli_args(
        ["test", "--only-agent", "missing", "--project-root", root_s],
        {},
    )
    m = _minimal_manifest(("solo",))

    @contextmanager
    def fake_bootstrap(**_kwargs: object):
        boot = MagicMock()
        boot.manifest = m
        boot.root = tmp_path
        boot.merged_template_vars = {}
        boot.project_ctx = MagicMock(providers_dir=None)
        yield boot

    with patch("abt.runner.stateless_prep.bootstrap_project", fake_bootstrap):
        with pytest.raises(RuntimeExecutionError, match="unknown agent 'missing'"):
            _sync_prepare_test(opts, manifest_override=None)


def test_sync_prepare_dispatch_requires_select() -> None:
    opts = RunnerInvokeOptions(command="dispatch", project_root=".", select="")
    with pytest.raises(ValueError, match="dispatch requires a workflow"):
        _sync_prepare_dispatch(opts, manifest_override=None)
