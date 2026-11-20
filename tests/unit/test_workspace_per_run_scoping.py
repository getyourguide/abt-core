"""Unit tests for per-run workspace scoping.

These tests are written against the NEW API and will fail until the
implementation is complete.  They cover:

- agent_run_dir_var ContextVar (replaces mcp_offload_run_id_var + run_results_dir_var)
- get_agent_run_dir() lookup + fallback
- FilesystemOffloadInterceptor reads dir from ContextVar (no constructor arg)
- MCP offloads land flat under run_dir/mcp_outputs/ (no run_id sub-nesting)
- Virtual paths stay consistent with /workspace/ mount
- _backend() routes /workspace/ to the per-run dir when passed one
"""

from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import patch

import pytest

from abt.mcps.interceptors import FilesystemOffloadInterceptor

# ---------------------------------------------------------------------------
# agent_run_dir_var ContextVar shape
# ---------------------------------------------------------------------------


class TestAgentRunDirVar:
    def test_var_is_exported(self):
        from abt.infra.io.workspace import agent_run_dir_var

        assert agent_run_dir_var is not None

    def test_var_name(self):
        from abt.infra.io.workspace import agent_run_dir_var

        assert agent_run_dir_var.name == "agent_run_dir"

    def test_default_is_none(self):
        from abt.infra.io.workspace import agent_run_dir_var

        assert agent_run_dir_var.get() is None

    def test_mcp_offload_run_id_var_is_gone(self):
        import abt.infra.io.workspace as ws

        assert not hasattr(ws, "mcp_offload_run_id_var"), (
            "mcp_offload_run_id_var must be removed; use agent_run_dir_var instead"
        )

    def test_run_results_dir_var_is_gone(self):
        import abt.infra.io.workspace as ws

        assert not hasattr(ws, "run_results_dir_var"), (
            "run_results_dir_var must be removed; workspace scoping is now done via agent_run_dir_var"
        )


# ---------------------------------------------------------------------------
# get_agent_run_dir()
# ---------------------------------------------------------------------------


class TestGetAgentRunDir:
    def test_function_is_exported(self):
        from abt.infra.io.workspace import get_agent_run_dir

        assert callable(get_agent_run_dir)

    def test_returns_context_var_when_set(self, tmp_path: Path):
        from abt.infra.io.workspace import agent_run_dir_var, get_agent_run_dir

        run_dir = tmp_path / "run_dir"
        token = agent_run_dir_var.set(run_dir)
        try:
            result = get_agent_run_dir()
            assert result == run_dir.resolve()
        finally:
            agent_run_dir_var.reset(token)

    def test_resolves_to_absolute(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from abt.infra.io.workspace import agent_run_dir_var, get_agent_run_dir

        monkeypatch.chdir(tmp_path)
        run_dir = Path("relative/run_dir")
        token = agent_run_dir_var.set(run_dir)
        try:
            result = get_agent_run_dir()
            assert result.is_absolute()
        finally:
            agent_run_dir_var.reset(token)

    def test_falls_back_to_run_results_dir_when_not_set(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Without a set ContextVar, falls back so SDK callers continue to work."""
        from abt.infra.io.workspace import agent_run_dir_var, get_agent_run_dir, get_run_results_dir

        assert agent_run_dir_var.get() is None
        monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
        monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)

        fallback = get_run_results_dir()
        assert get_agent_run_dir() == fallback


# ---------------------------------------------------------------------------
# FilesystemOffloadInterceptor — new signature (no run_results_dir arg)
# ---------------------------------------------------------------------------


class TestInterceptorSignature:
    def test_constructor_has_no_run_results_dir_param(self):
        sig = inspect.signature(FilesystemOffloadInterceptor.__init__)
        assert "run_results_dir" not in sig.parameters, (
            "run_results_dir must be removed from FilesystemOffloadInterceptor.__init__; "
            "it reads from agent_run_dir_var dynamically"
        )

    def test_constructor_accepts_min_chars(self, tmp_path: Path):
        interceptor = FilesystemOffloadInterceptor(min_chars=100)
        assert interceptor.min_chars == 100

    def test_constructor_no_args(self):
        interceptor = FilesystemOffloadInterceptor()
        assert interceptor is not None


# ---------------------------------------------------------------------------
# _backend() routes /workspace/ to the per-run dir
# ---------------------------------------------------------------------------


class TestBackendPerRunRouting:
    def test_backend_workspace_route_uses_per_run_dir(self, tmp_path: Path):
        """When given a per-run dir (e.g. run_results_dir/rid), /workspace/ is scoped to it."""
        from abt.runtime.agent_backend import build_agent_backend as _backend

        pkg = tmp_path / "pkg"
        (pkg / ".agents").mkdir(parents=True)
        ext = tmp_path / "ext"
        ext.mkdir()
        ws = tmp_path / "proj"
        run_dir = ws / "target" / "run_results" / "20260101_120000_abc123"
        ctx = ws / "target" / "context"
        run_dir.mkdir(parents=True)
        ctx.mkdir(parents=True)

        with patch("abt.runtime.agent_backend.get_package_root", return_value=pkg):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=ext):
                backend = _backend(run_results_dir=run_dir)

        ws_backend = backend.routes["/workspace/"]
        assert Path(ws_backend.cwd) == run_dir.resolve(), (
            f"/workspace/ must be rooted at the per-run dir, got {ws_backend.cwd}"
        )

    def test_backend_context_route_unaffected(self, tmp_path: Path):
        """/workspace/context/ still points to target/context regardless of per-run dir."""
        from abt.runtime.agent_backend import build_agent_backend as _backend

        pkg = tmp_path / "pkg"
        (pkg / ".agents").mkdir(parents=True)
        ext = tmp_path / "ext"
        ext.mkdir()
        ws = tmp_path / "proj"
        run_dir = ws / "target" / "run_results" / "rid123"
        ctx = ws / "target" / "context"
        run_dir.mkdir(parents=True)
        ctx.mkdir(parents=True)

        with patch("abt.runtime.agent_backend.get_package_root", return_value=pkg):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=ext):
                backend = _backend(run_results_dir=run_dir)

        ctx_backend = backend.routes["/workspace/context/"]
        assert Path(ctx_backend.cwd) == ctx.resolve()

    def test_two_runs_have_distinct_workspace_roots(self, tmp_path: Path):
        """Different run dirs produce distinct /workspace/ roots — no shared state."""
        from abt.runtime.agent_backend import build_agent_backend as _backend

        pkg = tmp_path / "pkg"
        (pkg / ".agents").mkdir(parents=True)
        ext = tmp_path / "ext"
        ext.mkdir()
        ws = tmp_path / "proj"
        (ws / "target" / "context").mkdir(parents=True)

        run_dir_a = ws / "target" / "run_results" / "run_a"
        run_dir_b = ws / "target" / "run_results" / "run_b"
        run_dir_a.mkdir(parents=True)
        run_dir_b.mkdir(parents=True)

        with patch("abt.runtime.agent_backend.get_package_root", return_value=pkg):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=ext):
                backend_a = _backend(run_results_dir=run_dir_a)
                backend_b = _backend(run_results_dir=run_dir_b)

        assert Path(backend_a.routes["/workspace/"].cwd) == run_dir_a.resolve()
        assert Path(backend_b.routes["/workspace/"].cwd) == run_dir_b.resolve()
        assert backend_a.routes["/workspace/"].cwd != backend_b.routes["/workspace/"].cwd


# ---------------------------------------------------------------------------
# Workspace invariants: no cross-run visibility via grep
# ---------------------------------------------------------------------------


class TestWorkspaceIsolationInvariant:
    def test_agent_cannot_grep_files_from_previous_run(self, tmp_path: Path):
        """Files written by run A must not appear in run B's /workspace/ grep."""
        from abt.runtime.agent_backend import build_agent_backend as _backend

        pkg = tmp_path / "pkg"
        (pkg / ".agents").mkdir(parents=True)
        ext = tmp_path / "ext"
        ext.mkdir()
        ws = tmp_path / "proj"
        (ws / "target" / "context").mkdir(parents=True)

        run_dir_a = ws / "target" / "run_results" / "run_a"
        run_dir_b = ws / "target" / "run_results" / "run_b"
        run_dir_a.mkdir(parents=True)
        run_dir_b.mkdir(parents=True)

        # Simulate run A writing a file
        secret_file = run_dir_a / "mcp_outputs" / "sensitive.json"
        secret_file.parent.mkdir(parents=True)
        secret_file.write_text('{"secret": "run_a_data"}', encoding="utf-8")

        with patch("abt.runtime.agent_backend.get_package_root", return_value=pkg):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=ext):
                backend_b = _backend(run_results_dir=run_dir_b)

        # Run B's backend should not find run A's sensitive file
        grep_result = backend_b.grep("run_a_data", path="/workspace/")
        assert grep_result.matches is None or grep_result.matches == [], (
            f"run B can see run A's data via grep: {grep_result.matches}"
        )

    def test_agent_cannot_ls_files_from_previous_run(self, tmp_path: Path):
        """ls /workspace/ in run B must not list run A's files."""
        from abt.runtime.agent_backend import build_agent_backend as _backend

        pkg = tmp_path / "pkg"
        (pkg / ".agents").mkdir(parents=True)
        ext = tmp_path / "ext"
        ext.mkdir()
        ws = tmp_path / "proj"
        (ws / "target" / "context").mkdir(parents=True)

        run_dir_a = ws / "target" / "run_results" / "run_a"
        run_dir_b = ws / "target" / "run_results" / "run_b"
        run_dir_a.mkdir(parents=True)
        run_dir_b.mkdir(parents=True)

        # Simulate run A writing many files
        for i in range(5):
            (run_dir_a / f"output_{i}.txt").write_text(f"run_a output {i}", encoding="utf-8")

        with patch("abt.runtime.agent_backend.get_package_root", return_value=pkg):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=ext):
                backend_b = _backend(run_results_dir=run_dir_b)

        ls_result = backend_b.ls("/workspace/")
        listed_names = {e.path for e in (ls_result.entries or [])}
        for i in range(5):
            assert f"/workspace/output_{i}.txt" not in listed_names, f"run B can see run A's output_{i}.txt via ls"
