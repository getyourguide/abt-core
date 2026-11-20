"""A tool spec that names no MCP source fails every compile. ``compile --live`` also fails when an MCP server can't be
asked for its tools or doesn't expose a tool a spec names; a compile that is not live never connects to check either."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from abt.artifacts import compile_manifest
from abt.contracts.events import CompileStep, EventBus, event_bus_scope_cm
from abt.exceptions import CompilationError
from abt.runtime.project_runtime import ProjectRuntime, project_runtime_var


@pytest.fixture(autouse=True)
def _own_mcp_registry() -> Iterator[None]:
    """A fresh registry per test: the process one may hold another test's sources or stubs."""
    token = project_runtime_var.set(ProjectRuntime())
    yield
    project_runtime_var.reset(token)


@pytest.fixture
def _live_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the suite-wide ``ABT_MOCK_EXTERNAL_CONTEXT=1``: a mocked compile tolerates unreachable servers."""
    from abt.infra.config.settings import reset_settings

    monkeypatch.delenv("ABT_MOCK_EXTERNAL_CONTEXT", raising=False)
    reset_settings()


def _server(tools: list[str] | None) -> type:
    """MCP client double listing *tools*, or failing auth (not retried) when *tools* is ``None``."""

    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def list_tools(self) -> list[SimpleNamespace]:
            if tools is None:
                raise PermissionError("401 unauthorized")
            return [SimpleNamespace(name=name, description="") for name in tools]

    return _Client


def _project(root: Path, *, tools: list[str], mcps: bool = True) -> Path:
    (root / "agents").mkdir(parents=True)
    listed = "".join(f"  - '{tool}'\n" for tool in tools)
    (root / "agents" / "docs.md").write_text(
        f"---\ndescription: Looks things up.\ntools:\n{listed}---\n\nLook it up.\n", encoding="utf-8"
    )
    if mcps:
        (root / "mcps").mkdir()
        (root / "mcps" / "docs_search.json").write_text('{"url": "https://mcp.invalid/mcp"}', encoding="utf-8")
    return root


def _live(root: Path, tools: list[str] | None) -> None:
    with patch("abt.mcps.adapter.build_mcp_adapter", _server(tools)):
        compile_manifest(root, live=True, use_partial_parse=False)


def _offline_compiles(root: Path) -> None:
    with patch("abt.mcps.adapter.build_mcp_adapter", _server(None)):
        assert "docs" in compile_manifest(root, use_partial_parse=False).agents


@pytest.mark.usefixtures("_live_mcp")
def test_a_failed_discovery_fails_live_compile(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["docs_search__lookup"])

    with pytest.raises(CompilationError, match=r"docs_search.*401 unauthorized") as exc:
        _live(root, None)

    assert exc.value.code == "E_MCP_TOOL_VALIDATION"
    _offline_compiles(root)


def test_a_mocked_live_compile_tolerates_a_failed_discovery(tmp_path: Path) -> None:
    """``--dry-run`` and ``ABT_MOCK_EXTERNAL_CONTEXT=1`` (set for every test here) promise no live dependencies."""
    root = _project(tmp_path, tools=["docs_search__lookup"])

    _live(root, None)


@pytest.mark.usefixtures("_live_mcp")
def test_a_failed_discovery_fails_live_compile_even_when_no_agent_uses_the_source(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=[])

    with pytest.raises(CompilationError, match="docs_search"):
        _live(root, None)


@pytest.mark.parametrize("mcps", [True, False], ids=["with-mcps-dir", "without-mcps-dir"])
@pytest.mark.parametrize("live", [False, True], ids=["offline", "live"])
def test_a_spec_naming_no_mcp_source_fails_compile(tmp_path: Path, mcps: bool, live: bool) -> None:
    root = _project(tmp_path, tools=["nosuchsource__search"], mcps=mcps)

    with pytest.raises(CompilationError, match="Unknown source 'nosuchsource' in spec 'nosuchsource__search'"):
        with patch("abt.mcps.adapter.build_mcp_adapter", _server(["lookup"])):
            compile_manifest(root, live=live, use_partial_parse=False)


@pytest.mark.parametrize("spec", ["docs_search__nope", "docs_search__list_*"])
def test_a_tool_the_server_does_not_expose_fails_live_compile(tmp_path: Path, spec: str) -> None:
    root = _project(tmp_path, tools=[spec])

    tool = spec.split("__")[1]
    with pytest.raises(CompilationError, match=re.escape(f"MCP source 'docs_search' has no tool '{tool}'")):
        _live(root, ["lookup", "search"])

    _offline_compiles(root)


def test_specs_the_server_resolves_pass_live_compile(tmp_path: Path) -> None:
    # ``Lookup`` matches ``lookup`` the way the runtime matches it (case, ``_`` and ``-`` ignored).
    root = _project(tmp_path, tools=["docs_search__lookup", "docs_search__Lookup", "docs_search__*"])

    _live(root, ["lookup", "search"])


def test_a_declared_but_uninstalled_package_spec_is_noted_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before ``abt deps`` runs, ``git__git_clone`` from a declared package can't be told from an unknown MCP source."""
    monkeypatch.delenv("ABT_PACKAGES_DIR", raising=False)
    root = _project(tmp_path, tools=["git__git_clone"], mcps=False)
    (root / "abt_packages.yml").write_text("packages:\n  - local: ../abt-git-tools\n", encoding="utf-8")

    messages: list[str] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(CompileStep, lambda event: messages.append(event.message))
        _live(root, [])

    assert [m for m in messages if "abt deps" in m] == [
        "⚠ compile did not check 1 tool spec(s) against MCP sources (git): "
        "abt_packages.yml declares packages that are not installed (run `abt deps`)."
    ]


@pytest.mark.parametrize("flags", [[], ["--live"]], ids=["default", "live"])
def test_cli_exits_non_zero_on_a_spec_naming_no_mcp_source(tmp_path: Path, flags: list[str]) -> None:
    from abt.cli import _cli

    root = _project(tmp_path / "proj", tools=["nosuchsource__search"], mcps=False)
    (root / "abt.yaml").write_text("profile: basic\n", encoding="utf-8")
    (root / "profiles.yaml").write_text(
        "basic:\n  target: dev\n  outputs:\n    dev:\n      model_id: openai:gpt-4.1-mini\n", encoding="utf-8"
    )
    args = ["compile", "--project-root", str(root), "--no-partial-parse", "--no-progress", *flags]

    result = CliRunner().invoke(_cli, args)

    assert result.exit_code != 0
    assert "nosuchsource__search" in result.output
