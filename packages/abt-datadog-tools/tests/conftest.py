"""Shared fixtures for abt-datadog-tools tests."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from abt.infra.module_loader import load_package_tools_module

_PKG_ROOT = Path(__file__).resolve().parent.parent
_root = str(_PKG_ROOT)
if _root in sys.path:
    sys.path.remove(_root)
sys.path.insert(0, _root)

TOOLS_DIR = _PKG_ROOT / "tools"


@pytest.fixture(autouse=True)
def _pup_on_path(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``pup`` resolvable so the unit tests pass on a host without it (CI runners).

    The tests mock every ``pup`` invocation, but the code first checks the binary exists on PATH.
    A real ``pup`` is left in place; the stub is never executed.
    """
    if shutil.which("pup"):
        return
    stub = tmp_path_factory.mktemp("pup-bin") / "pup"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}")


def load_datadog_tools():
    """(Re-)execute the ``tools/__init__.py`` package, returning the top-level module."""
    return load_package_tools_module(TOOLS_DIR)


def find_submodule(filename: str):
    """Locate an already-imported submodule (e.g. ``_spec.py``) by its source file."""
    target = (TOOLS_DIR / filename).resolve()
    for mod in list(sys.modules.values()):
        path = getattr(mod, "__file__", None)
        if path and Path(path).resolve() == target:
            return mod
    raise RuntimeError(f"abt-datadog-tools submodule not loaded: {filename}")


FAKE_METRICS_SPEC = {
    "version": "2.4.1",
    "commands": [
        {
            "name": "metrics",
            "full_path": "metrics",
            "read_only": True,
            "subcommands": [
                {
                    "name": "list",
                    "full_path": "metrics list",
                    "description": "List metrics",
                    "read_only": True,
                    "args": [],
                    "flags": [
                        {"name": "--from", "type": "string", "default": "1h"},
                        {"name": "--limit", "type": "int", "default": "50"},
                    ],
                },
                {
                    "name": "get",
                    "full_path": "metrics get",
                    "description": "Get one metric",
                    "read_only": True,
                    "args": [{"name": "metric_name", "type": "string", "required": True}],
                    "flags": [],
                },
                {
                    "name": "timeseries",
                    "full_path": "metrics timeseries",
                    "description": "Query from a request file",
                    "read_only": True,
                    "args": [],
                    "flags": [{"name": "--file", "type": "string"}, {"name": "--output-file", "type": "string"}],
                },
                {
                    "name": "submit",
                    "full_path": "metrics submit",
                    "description": "Submit a metric",
                    "read_only": False,
                    "args": [],
                    "flags": [{"name": "--value", "type": "float"}, {"name": "--file", "type": "string"}],
                },
            ],
        }
    ],
    "query_syntax": {"note": "metric:{filter}"},
    "anti_patterns": ["don't fetch and count locally"],
}

FAKE_WORKFLOWS_SPEC = {
    "version": "2.4.1",
    "commands": [
        {
            "name": "workflows",
            "full_path": "workflows",
            "read_only": True,
            "subcommands": [
                {
                    "name": "instances",
                    "full_path": "workflows instances",
                    "read_only": True,
                    "subcommands": [
                        {
                            "name": "list",
                            "full_path": "workflows instances list",
                            "description": "List instances",
                            "read_only": True,
                            "args": [{"name": "workflow_id", "type": "string", "required": True}],
                            "flags": [{"name": "--limit", "type": "int", "default": "10"}],
                        }
                    ],
                }
            ],
        }
    ],
}


GOOD_CREDS = {"api_key": "test-api-key", "app_key": "test-app-key", "site": "datadoghq.com"}


class FakeProfile:
    def __init__(self, creds: dict[str, str]) -> None:
        self._creds = creds

    def get_credentials(self, namespace: str) -> dict[str, str]:
        assert namespace == "datadog"
        return self._creds


def use_profile(monkeypatch: pytest.MonkeyPatch, creds: dict[str, str]) -> None:
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: FakeProfile(creds))


def run(returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    return MagicMock(truncated=False, returncode=returncode, stdout=stdout, stderr=stderr)


def spec_stdout(domain: str) -> str:
    by_domain = {"metrics": FAKE_METRICS_SPEC, "workflows": FAKE_WORKFLOWS_SPEC}
    return json.dumps(by_domain[domain])


def compact_stdout() -> str:
    names = ["metrics", "workflows", "api", "setup"]
    return json.dumps({"version": "2.4.1", "commands": [{"name": n} for n in dict.fromkeys(names)]})


def dispatch(exec_result: MagicMock):
    """``run_capped`` stand-in: serves schema calls, returns *exec_result* for everything else."""

    def side_effect(cmd, **kwargs):
        if cmd[:3] == ["pup", "agent", "schema"]:
            if "--compact" in cmd:
                return run(0, stdout=compact_stdout())
            domain = cmd[3]
            if domain in {"metrics", "workflows"}:
                return run(0, stdout=spec_stdout(domain))
            return run(1, stderr=f"Error: unknown command '{domain}' under 'pup'; valid subcommands: metrics")
        return exec_result

    return side_effect


__all__ = [
    "FAKE_METRICS_SPEC",
    "FAKE_WORKFLOWS_SPEC",
    "GOOD_CREDS",
    "TOOLS_DIR",
    "FakeProfile",
    "compact_stdout",
    "dispatch",
    "find_submodule",
    "load_datadog_tools",
    "run",
    "spec_stdout",
    "use_profile",
]
