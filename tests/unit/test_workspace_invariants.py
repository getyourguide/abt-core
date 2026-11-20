"""Cross-cutting invariant tests for workspace semantics.

These tests inspect source code and public API signatures to prevent
regressions of the workspace refactoring. They catch:
- Stale /tmp/abt-workspace fallback paths
- Old target/workspace/run_results nesting
- workspace_dir parameter names that should be run_results_dir
- Missing AGENT_WORKSPACE_DIR handling
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "abt"


def _python_files() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


# ---------------------------------------------------------------------------
# No /tmp/abt-workspace fallback
# ---------------------------------------------------------------------------


class TestNoTmpFallback:
    """No source file should reference /tmp/abt-workspace."""

    @pytest.mark.parametrize("py_file", _python_files(), ids=lambda p: str(p.relative_to(SRC_ROOT)))
    def test_no_tmp_abt_workspace_reference(self, py_file: Path):
        content = py_file.read_text(encoding="utf-8")
        assert "/tmp/abt-workspace" not in content, (
            f"{py_file.relative_to(SRC_ROOT)} still references /tmp/abt-workspace"
        )


# ---------------------------------------------------------------------------
# No old nested target/workspace/run_results path
# ---------------------------------------------------------------------------


class TestNoOldNesting:
    """No source file should construct the old target/workspace/run_results path."""

    @pytest.mark.parametrize("py_file", _python_files(), ids=lambda p: str(p.relative_to(SRC_ROOT)))
    def test_no_artifacts_workspace_run_results(self, py_file: Path):
        content = py_file.read_text(encoding="utf-8")
        assert "target/workspace/run_results" not in content, (
            f"{py_file.relative_to(SRC_ROOT)} still uses old nested path"
        )

    @pytest.mark.parametrize("py_file", _python_files(), ids=lambda p: str(p.relative_to(SRC_ROOT)))
    def test_no_artifacts_workspace_segment(self, py_file: Path):
        """Even partial old nesting (target/workspace) should not appear in path constructs."""
        content = py_file.read_text(encoding="utf-8")
        for i, line in enumerate(content.splitlines(), 1):
            if "target/workspace" in line:
                if line.lstrip().startswith("#") or line.lstrip().startswith('"""'):
                    continue
                pytest.fail(f"{py_file.relative_to(SRC_ROOT)}:{i} has 'target/workspace' in code: {line.strip()}")


# ---------------------------------------------------------------------------
# API signature checks: no workspace_dir parameter in public APIs
# ---------------------------------------------------------------------------


class TestAPISignatures:
    """Public-facing functions must use run_results_dir, not workspace_dir."""

    def test_workspace_module_get_function_signature(self):
        from abt.infra.io.workspace import get_run_results_dir

        sig = inspect.signature(get_run_results_dir)
        assert "workspace_dir" not in sig.parameters

    def test_create_agent_from_config_signature(self):
        from abt.runtime import create_agent_from_config

        sig = inspect.signature(create_agent_from_config)
        assert "workspace_dir" not in sig.parameters
        assert "run_results_dir" in sig.parameters

    def test_run_agent_signature(self):
        from abt.core.orchestrator import run_agent

        sig = inspect.signature(run_agent)
        assert "workspace_dir" not in sig.parameters
        assert "run_results_dir" in sig.parameters

    def test_aget_config_signature(self):
        from abt.runtime import aget_config

        sig = inspect.signature(aget_config)
        assert "workspace_dir" not in sig.parameters
        assert "run_results_dir" in sig.parameters

    def test_get_config_signature(self):
        from abt.runtime import get_config

        sig = inspect.signature(get_config)
        assert "workspace_dir" not in sig.parameters
        assert "run_results_dir" in sig.parameters

    def test_abt_facade_get_config_signature(self):
        from abt import AgentBuildTool

        sig = inspect.signature(AgentBuildTool.get_config)
        assert "workspace_dir" not in sig.parameters
        assert "run_results_dir" in sig.parameters


# ---------------------------------------------------------------------------
# Context var naming
# ---------------------------------------------------------------------------


class TestContextVarNaming:
    """The context var must be agent_run_dir_var."""

    def test_agent_run_dir_var_name(self):
        from abt.infra.io.workspace import agent_run_dir_var

        assert agent_run_dir_var.name == "agent_run_dir"

    def test_no_workspace_dir_var_export(self):
        import abt.infra.io.workspace as ws

        assert not hasattr(ws, "workspace_dir_var")

    def test_no_get_workspace_dir_function(self):
        import abt.infra.io.workspace as ws

        assert not hasattr(ws, "get_workspace_dir")

    def test_no_mcp_offload_run_id_var(self):
        import abt.infra.io.workspace as ws

        assert not hasattr(ws, "mcp_offload_run_id_var"), (
            "mcp_offload_run_id_var removed; functionality consolidated into agent_run_dir_var"
        )

    def test_no_run_results_dir_var(self):
        import abt.infra.io.workspace as ws

        assert not hasattr(ws, "run_results_dir_var"), (
            "run_results_dir_var removed; per-run scoping is now done via agent_run_dir_var"
        )


# ---------------------------------------------------------------------------
# ProjectContext field naming
# ---------------------------------------------------------------------------


class TestProjectContextFields:
    """ProjectContext must use workspace + run_results_dir, not workspace_dir."""

    def test_has_workspace_field(self):
        import dataclasses

        from abt.project import ProjectContext

        field_names = {f.name for f in dataclasses.fields(ProjectContext)}
        assert "workspace" in field_names

    def test_has_run_results_dir_field(self):
        import dataclasses

        from abt.project import ProjectContext

        field_names = {f.name for f in dataclasses.fields(ProjectContext)}
        assert "run_results_dir" in field_names

    def test_no_workspace_dir_field(self):
        import dataclasses

        from abt.project import ProjectContext

        field_names = {f.name for f in dataclasses.fields(ProjectContext)}
        assert "workspace_dir" not in field_names


# ---------------------------------------------------------------------------
# Virtual mount: /workspace/ maps to run_results_dir
# ---------------------------------------------------------------------------


class TestVirtualMountConsistency:
    def test_backend_routes_workspace_to_run_results(self, tmp_path: Path):
        """The /workspace/ virtual mount must map to run_results_dir."""
        from unittest.mock import patch

        from abt.runtime.agent_backend import build_agent_backend as _backend

        ws = tmp_path / "proj"
        rr = ws / "target" / "run_results"
        ctx_root = ws / "target" / "context"
        rr.mkdir(parents=True)
        ctx_root.mkdir(parents=True)
        (ctx_root / "local").mkdir()
        (ctx_root / "local" / "playbook.md").write_text("body", encoding="utf-8")

        with patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path / "pkg"):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "ext"):
                backend = _backend(run_results_dir=rr)

        routes = backend.routes
        assert "/workspace/" in routes
        ws_backend = routes["/workspace/"]
        assert Path(ws_backend.cwd) == rr.resolve()
        assert "/workspace/context/" in routes
        assert Path(routes["/workspace/context/"].cwd) == ctx_root.resolve()

    def test_read_workspace_context_resolves_under_target_context_not_run_results(self, tmp_path: Path):
        """Symlink run_results/context → target/context is insufficient: Path.resolve() escapes.

        Virtual paths /workspace/context/... must route to target/context so FilesystemBackend
        security checks pass after canonicalization.
        """
        from unittest.mock import patch

        from abt.runtime.agent_backend import build_agent_backend as _backend

        ws = tmp_path / "proj"
        rr = ws / "target" / "run_results"
        ctx_root = ws / "target" / "context"
        rr.mkdir(parents=True)
        ctx_root.mkdir(parents=True)
        (ctx_root / "local").mkdir()
        (ctx_root / "local" / "incident_playbook.md").write_text("# playbook", encoding="utf-8")
        # Mirror orchestrator: symlink so duplicate path exists under run_results
        os.symlink(ctx_root, rr / "context", target_is_directory=True)

        with patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path / "pkg"):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "ext"):
                composite = _backend(run_results_dir=rr)

        out = composite.read("/workspace/context/local/incident_playbook.md", offset=0, limit=50)
        assert out.error is None
        assert out.file_data is not None
        assert "playbook" in out.file_data["content"]
