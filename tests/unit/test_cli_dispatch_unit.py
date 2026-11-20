"""Unit tests for ``abt dispatch`` CLI (dry-run compose + error paths)."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.cli import _cli
from abt.runner.core import AbtRunnerResult
from abt.workflows import WorkflowResource
from abt.workflows.schema import PlainEdge

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _agent(name: str, *, compiled_prompts: list[str] | None = None) -> AgentResource:
    """Pass ``compiled_prompts=[]`` explicitly to model an agent with no turns."""
    prompts = ["ping"] if compiled_prompts is None else list(compiled_prompts)
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="sys",
        compiled_prompts=prompts,
        prompt_refs=prompts,
    )


def _manifest(*, wf: AgentResource) -> WritableManifest:
    pm = {wf.name: []}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={wf.name: wf},
        parent_map=pm,
        child_map=pm,
        skills=[],
        mcps=[],
    )


def _workflow_manifest(*, wf: AgentResource, workflow_name: str) -> WritableManifest:
    """A manifest with *wf* wrapped in a one-node workflow named *workflow_name*."""
    m = _manifest(wf=wf)
    m.workflows[workflow_name] = WorkflowResource(
        unique_id=f"workflow.t.{workflow_name}",
        name=workflow_name,
        edges=(PlainEdge(source="START", target=wf.name), PlainEdge(source=wf.name, target="END")),
        source_path="workflows/flow.yaml",
    )
    return m


def _fake_bootstrap(manifest: WritableManifest, root: Path, *, merged_template_vars: dict | None = None):
    """Fake for ``abt.runner.stateless_prep.bootstrap_project`` (runner bootstrap choke point)."""

    @contextmanager
    def _cm(**_kwargs: object):
        yield SimpleNamespace(
            manifest=manifest,
            root=root,
            merged_template_vars=merged_template_vars or {},
            project_ctx=SimpleNamespace(
                providers_dir=None,
                run_results_dir=root / "rr",
                workspace=root / "ws",
            ),
        )

    return _cm


def test_cli_dispatch_rejects_an_agent_selector(tmp_path: Path) -> None:
    """``abt dispatch`` rejects an agent name, even one with no ``sources:`` of its own, and points to ``abt run``."""
    from abt.exceptions import AbtError

    m = _manifest(wf=_agent("empty", compiled_prompts=[]))
    prof = MagicMock()
    runner = CliRunner()
    with (
        patch("abt.runner.stateless_prep.bootstrap_project", _fake_bootstrap(m, tmp_path)),
        patch("abt.runner.core._runner_file_log_capture", lambda *a, **k: nullcontext()),
        patch("abt.cli.dispatch.prepare_cli_logging"),
        patch("abt.runtime_context.get_profile", return_value=prof),
        pytest.raises(AbtError, match="'empty' is an agent, not a workflow.*abt run -s empty"),
    ):
        runner.invoke(
            _cli,
            ["dispatch", "-s", "empty", "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )


def test_cli_dispatch_without_select_is_a_usage_error(tmp_path: Path) -> None:
    from abt.exceptions import AbtError

    runner = CliRunner()
    with (
        patch("abt.cli.dispatch.prepare_cli_logging"),
        pytest.raises(AbtError, match="Missing -s/--select WORKFLOW"),
    ):
        runner.invoke(_cli, ["dispatch", "--project-root", str(tmp_path)], catch_exceptions=False)


def test_cli_dispatch_bad_vars_abt_error(tmp_path: Path) -> None:
    from abt.exceptions import AbtError

    runner = CliRunner()
    with (
        patch("abt.cli.dispatch.prepare_cli_logging"),
        pytest.raises(AbtError, match="vars"),
    ):
        runner.invoke(
            _cli,
            ["dispatch", "-s", "x", "--vars", "{bad", "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )


def test_cli_dispatch_bootstrap_value_error_wraps_compilation_error(tmp_path: Path) -> None:
    from abt.exceptions import RuntimeExecutionError

    @contextmanager
    def _boom(**_kwargs: object):
        raise ValueError("bad compile")
        yield  # pragma: no cover

    runner = CliRunner()
    with (
        patch("abt.runner.stateless_prep.bootstrap_project", _boom),
        patch("abt.runner.core._runner_file_log_capture", lambda *a, **k: nullcontext()),
        patch("abt.cli.dispatch.prepare_cli_logging"),
        pytest.raises(RuntimeExecutionError, match="bad compile"),
    ):
        runner.invoke(
            _cli,
            ["dispatch", "-s", "any", "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )


def test_cli_dispatch_run_value_error_maps_to_typed_abt_error(tmp_path: Path) -> None:
    """A run-phase ValueError surfaces as a typed AbtError with exit code 1.

    The runner shim normalizes boundary ValueErrors to ``RuntimeExecutionError`` (same exit code).
    """
    from abt.exceptions import AbtError

    m = _workflow_manifest(wf=_agent("go"), workflow_name="go-flow")
    prof = MagicMock()
    runner = CliRunner()
    with (
        patch("abt.runner.stateless_prep.bootstrap_project", _fake_bootstrap(m, tmp_path)),
        patch("abt.runner.core._runner_file_log_capture", lambda *a, **k: nullcontext()),
        patch("abt.cli.dispatch.prepare_cli_logging"),
        patch("abt.runtime_context.get_profile", return_value=prof),
        patch(
            "abt.commands.dispatch_run.run_manifest_workflow",
            new_callable=AsyncMock,
            side_effect=ValueError("runtime boom"),
        ),
        pytest.raises(AbtError, match="runtime boom") as exc_info,
    ):
        runner.invoke(
            _cli,
            ["dispatch", "-s", "go-flow", "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )
    assert exc_info.value.exit_code == 1


def test_cli_dispatch_manifest_flag_skips_bootstrap(tmp_path: Path) -> None:
    """abt dispatch --manifest <path> loads the manifest directly and hands it to the runner."""

    m = _manifest(wf=_agent("go"))
    mf = tmp_path / "manifest.json"
    mf.write_text(m.model_dump_json(), encoding="utf-8")
    captured: dict[str, object] = {}
    runner = CliRunner()

    def _fake_invoke(command: str, *, project_root: str, manifest=None, **kwargs):
        captured["command"] = command
        captured["manifest"] = manifest
        return AbtRunnerResult(
            success=True,
            result=SimpleNamespace(ok=True, text="done", error=None, warning=None, footnote=None),
        )

    with (
        patch("abt.cli.dispatch.prepare_cli_logging"),
        patch("abt.cli.dispatch.invoke_runner_for_cli", _fake_invoke),
    ):
        result = runner.invoke(
            _cli,
            ["dispatch", "-s", "go", "--manifest", str(mf), "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )
    assert result.exit_code == 0, result.output
    assert captured["command"] == "dispatch"
    loaded = captured["manifest"]
    assert isinstance(loaded, WritableManifest)
    assert "go" in loaded.agents


def test_cli_dispatch_manifest_flag_forwards_cli_vars_to_loader(tmp_path: Path) -> None:
    """``abt dispatch --manifest … --vars '{…}'`` must pass CLI vars into ``load_manifest_file``.

    The manifest-only path must forward ``--vars`` to
    ``load_manifest_file(mf, root, target=..., profiles_dir=...)``, or source/retriever templating
    falls back to ``abt.yaml`` only.
    We assert the loader sees the parsed vars; downstream use of
    ``merged_template_vars`` is covered by ``test_manifest_only_load_merges_cli_vars``
    in ``test_track_b_invariants.py``.
    """
    m = _manifest(wf=_agent("go"))
    mf = tmp_path / "manifest.json"
    mf.write_text(m.model_dump_json(), encoding="utf-8")

    captured: dict[str, object] = {}

    def _fake_loader(manifest_file, project_root, *, target, profiles_dir, cli_vars=None):
        captured["cli_vars"] = cli_vars
        return m, Path(project_root).resolve(), cli_vars or {}, None

    def _fake_invoke(command: str, *, project_root: str, manifest=None, **kwargs):
        return AbtRunnerResult(
            success=True,
            result=SimpleNamespace(ok=True, text="ok", error=None, warning=None, footnote=None),
        )

    runner = CliRunner()
    with (
        patch("abt.commands.manifest_file.load_manifest_file", _fake_loader),
        patch("abt.cli.dispatch.prepare_cli_logging"),
        patch("abt.cli.dispatch.invoke_runner_for_cli", _fake_invoke),
    ):
        result = runner.invoke(
            _cli,
            [
                "dispatch",
                "-s",
                "go",
                "--manifest",
                str(mf),
                "--project-root",
                str(tmp_path),
                "--vars",
                '{"shared": "from_cli", "only_cli": "c"}',
            ],
            catch_exceptions=False,
        )

    assert result.exit_code == 0, result.output
    forwarded = captured.get("cli_vars")
    assert forwarded == {"shared": "from_cli", "only_cli": "c"}, (
        f"dispatch must forward parsed --vars into load_manifest_file; got {forwarded!r}"
    )


def test_cli_dispatch_manifest_flag_missing_file_exits_nonzero(tmp_path: Path) -> None:
    """abt dispatch --manifest <non-existent-path> exits with an AbtError."""
    from abt.exceptions import AbtError

    runner = CliRunner()
    with (
        patch("abt.cli.dispatch.prepare_cli_logging"),
        pytest.raises(AbtError, match="not found"),
    ):
        runner.invoke(
            _cli,
            ["dispatch", "-s", "go", "--manifest", str(tmp_path / "no_such.json")],
            catch_exceptions=False,
        )


def test_cli_dispatch_run_path_runner_mocked(tmp_path: Path) -> None:
    captured: dict[str, object] = {}
    runner = CliRunner()

    def _fake_invoke(command: str, *, project_root: str, manifest=None, **kwargs):
        captured["command"] = command
        captured["select"] = kwargs.get("select")
        return AbtRunnerResult(
            success=True,
            result=SimpleNamespace(ok=True, text="ok", error=None, warning=None, footnote=None),
        )

    with (
        patch("abt.cli.dispatch.prepare_cli_logging"),
        patch("abt.cli.dispatch.invoke_runner_for_cli", _fake_invoke),
    ):
        result = runner.invoke(
            _cli,
            ["dispatch", "-s", "go", "--project-root", str(tmp_path)],
            catch_exceptions=False,
        )
    assert result.exit_code == 0, result.output
    assert captured["command"] == "dispatch"
    assert captured["select"] == "go"
