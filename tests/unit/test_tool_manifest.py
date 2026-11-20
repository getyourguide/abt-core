"""``manifest.tools``: compile records Python tools, validates agents' ``tools:``, and the runtime loads lazily."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.exceptions import CompilationError
from abt.runtime.tool_registry import ManifestToolRegistry, ToolModuleLoadError
from abt.runtime.tooling_resolver import ToolingResolver

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_ECHO = '''\
from langchain_core.tools import tool

@tool
def echo(text: str) -> str:
    """Echo text back."""
    return text

echo.metadata = {"idempotent": True}
'''

_BROKEN = '''\
import module_that_does_not_exist
from langchain_core.tools import tool

@tool
def broken_tool(text: str) -> str:
    """Never loads."""
    return text
'''


def _project(root: Path, *, tools: list[str], files: dict[str, str]) -> Path:
    (root / "abt.yaml").write_text("name: p\n", encoding="utf-8")
    (root / "agents").mkdir()
    (root / "agents" / "a.md").write_text(
        f"---\ndescription: d\ntools: [{', '.join(tools)}]\n---\nhi\n", encoding="utf-8"
    )
    (root / "tools").mkdir()
    for name, body in files.items():
        (root / "tools" / name).write_text(body, encoding="utf-8")
    return root


def test_compile_records_tools_in_the_manifest(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["echo"], files={"echo.py": _ECHO})
    manifest = compile_manifest(root)
    tool = manifest.tools["echo"]
    assert (tool.origin, tool.file) == ("project", "echo.py")
    assert tool.description == "Echo text back."
    assert tool.args_schema["properties"]["text"]["type"] == "string"


def test_live_compile_rejects_an_unknown_tool_with_a_hint(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["ecoh"], files={"echo.py": _ECHO})
    with pytest.raises(CompilationError, match=r"'ecoh' not found\. Did you mean 'echo'\?") as exc:
        compile_manifest(root)
    assert exc.value.code == "E_UNKNOWN_TOOL_REF"


def test_lax_compile_rejects_an_unknown_tool(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["ecoh"], files={"echo.py": _ECHO})
    with pytest.raises(CompilationError, match=r"'ecoh' not found") as exc:
        compile_manifest(root, live=False)
    assert exc.value.code == "E_UNKNOWN_TOOL_REF"


def test_live_compile_reports_the_import_error_behind_a_missing_tool(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["broken_tool"], files={"echo.py": _ECHO, "broken.py": _BROKEN})
    with pytest.raises(CompilationError, match=r"(?s)'broken_tool' is not loaded.*module_that_does_not_exist"):
        compile_manifest(root)


def test_live_compile_ignores_a_broken_module_no_agent_uses(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["echo"], files={"echo.py": _ECHO, "broken.py": _BROKEN})
    assert set(compile_manifest(root, live=True).tools) == {"echo"}


def test_live_compile_does_not_treat_package_or_mcp_specs_as_python_tools() -> None:
    from types import SimpleNamespace

    from abt.artifacts.compile_workflow.phase_finalize import _validate_tool_refs
    from abt.runtime.tool_registry import ToolRegistry

    agent = SimpleNamespace(tools=["mcp__github__search", "git__git_log"], loom_remote=None)
    wired = SimpleNamespace(agent_resources={"a": agent})
    _validate_tool_refs(wired, ToolRegistry())


def _registry(tmp_path: Path, files: dict[str, str]) -> tuple[ManifestToolRegistry, Path]:
    root = _project(tmp_path, tools=[], files=files)
    manifest = compile_manifest(root, live=False)
    registry = ManifestToolRegistry(
        manifest.tools, manifest.tool_import_errors, tools_dir=root / "tools", packages_dir=root / ".abt_packages"
    )
    return registry, root


def test_registry_imports_only_the_module_behind_a_requested_tool(tmp_path: Path) -> None:
    marker = tmp_path / "other_imported"
    other = f'from pathlib import Path\nPath({str(marker)!r}).write_text("x")\n' + _ECHO.replace("echo", "other")
    registry, _ = _registry(tmp_path, {"echo.py": _ECHO, "other.py": other})
    marker.unlink()  # compile imported every module; only the registry's behaviour is under test

    assert registry.get("echo") is not None
    assert not marker.exists()
    assert registry.get("other") is not None
    assert marker.exists()


def test_registry_explains_a_tool_whose_module_failed_at_compile(tmp_path: Path) -> None:
    registry, _ = _registry(tmp_path, {"echo.py": _ECHO, "broken.py": _BROKEN})
    assert registry.get("broken_tool") is None
    assert "module_that_does_not_exist" in registry.failures_for("broken_tool")[0]
    assert registry.failures_for("echo") == []
    assert registry.failures_for("typo") == []


def test_registry_ties_a_failure_after_compile_to_the_tools_in_that_module(tmp_path: Path) -> None:
    registry, root = _registry(tmp_path, {"echo.py": _ECHO})
    (root / "tools" / "echo.py").write_text(_BROKEN.replace("broken_tool", "echo"), encoding="utf-8")
    assert registry.get("echo") is None
    assert registry.failures_for("echo")
    assert registry.failures_for("typo") == []


@pytest.mark.asyncio
async def test_resolver_raises_the_import_error_for_a_lazily_failed_tool(tmp_path: Path) -> None:
    registry, root = _registry(tmp_path, {"echo.py": _ECHO, "broken.py": _BROKEN})
    resolver = ToolingResolver(
        tools_registry=registry, package_root=root, project_root=root, few_shots_dir=root / "few"
    )
    assert len(await resolver.aload_tools(["echo"], agent_name="a", run_results_dir=root / "rr")) == 1
    with pytest.raises(ToolModuleLoadError, match="module_that_does_not_exist"):
        await resolver.aload_tools(["broken_tool"], agent_name="a", run_results_dir=root / "rr")


def test_registry_ignores_a_tool_the_module_no_longer_defines(tmp_path: Path) -> None:
    registry, root = _registry(tmp_path, {"echo.py": _ECHO})
    (root / "tools" / "echo.py").write_text("X = 1\n", encoding="utf-8")
    assert registry.get("echo") is None


def test_registry_loads_an_installed_package_through_its_init(tmp_path: Path) -> None:
    pkg_tools = tmp_path / ".abt_packages" / "demo-pkg" / "tools"
    pkg_tools.mkdir(parents=True)
    (pkg_tools / "_core.py").write_text("VALUE = 'ok'\n")
    (pkg_tools / "leaf.py").write_text(
        "from langchain_core.tools import tool\nfrom ._core import VALUE\n"
        '@tool\ndef demo_tool(x: str) -> str:\n    """Demo."""\n    return VALUE + x\n'
    )
    (pkg_tools / "__init__.py").write_text("from .leaf import demo_tool\n")
    root = _project(tmp_path, tools=[], files={})
    from abt.contracts.tools import package_origin
    from abt.runtime.base import discover_tools
    from abt.runtime.tool_registry import build_tool_resources

    resources = build_tool_resources(discover_tools(root / "tools", project_root=root))
    assert (resources["demo_tool"].origin, resources["demo_tool"].file) == (package_origin("demo-pkg"), "__init__.py")

    registry = ManifestToolRegistry(resources, tools_dir=root / "tools", packages_dir=root / ".abt_packages")
    assert registry.get("demo_tool") is not None


_OPAQUE_ARG = """\
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict

class Opaque:
    pass

class Args(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    thing: Opaque

opaque_tool = StructuredTool.from_function(
    func=lambda thing: "x", name="opaque_tool", description="Takes an argument JSON Schema cannot describe.", args_schema=Args
)
"""


def test_compile_survives_a_tool_whose_arguments_have_no_json_schema(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["opaque_tool"], files={"opaque.py": _OPAQUE_ARG})
    manifest = compile_manifest(root)
    assert manifest.tools["opaque_tool"].args_schema == {}


def test_live_compile_skips_a_loom_remote_agent_whose_tools_live_on_its_producer() -> None:
    from types import SimpleNamespace

    from abt.artifacts.compile_workflow.phase_finalize import _validate_tool_refs
    from abt.runtime.tool_registry import ToolRegistry

    remote = SimpleNamespace(tools=["only_on_producer"], loom_remote=object())
    _validate_tool_refs(SimpleNamespace(agent_resources={"r": remote}), ToolRegistry())


@pytest.mark.parametrize("file", ["../escape.py", "/etc/evil.py", "sub/dir.py", "..", "tool.txt", "", "a\\b.py"])
def test_manifest_rejects_a_tool_file_that_is_not_a_module_name(file: str) -> None:
    from pydantic import ValidationError

    from abt.contracts.tools import ToolResource

    with pytest.raises(ValidationError, match="file must be a module file name"):
        ToolResource(name="t", origin="project", file=file)


@pytest.mark.parametrize(
    "origin", ["", "demo-pkg", "package:", "package:..", "package:a/b", "package:/abs", "project/x"]
)
def test_manifest_rejects_a_tool_origin_that_is_not_project_or_a_package_dir(origin: str) -> None:
    from pydantic import ValidationError

    from abt.contracts.tools import ToolResource

    with pytest.raises(ValidationError, match="origin must be"):
        ToolResource(name="t", origin=origin, file="t.py")


def test_a_package_installed_as_project_is_not_mistaken_for_the_projects_own_tools(tmp_path: Path) -> None:
    from abt.contracts.tools import package_origin
    from abt.runtime.base import discover_tools
    from abt.runtime.tool_registry import build_tool_resources

    pkg_tools = tmp_path / ".abt_packages" / "project" / "tools"
    pkg_tools.mkdir(parents=True)
    (pkg_tools / "leaf.py").write_text(_ECHO.replace("echo", "from_package"))
    (pkg_tools / "__init__.py").write_text("from .leaf import from_package\n")
    root = _project(tmp_path, tools=[], files={"leaf.py": _ECHO.replace("echo", "from_project")})

    resources = build_tool_resources(discover_tools(root / "tools", project_root=root))
    assert resources["from_package"].origin == package_origin("project")
    assert resources["from_project"].origin == "project"
    registry = ManifestToolRegistry(resources, tools_dir=root / "tools", packages_dir=root / ".abt_packages")
    assert registry.get("from_package") is not None
    assert registry.get("from_project") is not None


def test_scanner_resolves_tools_from_the_supplied_project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.runtime import config_scanner

    root = _project(tmp_path, tools=["echo"], files={})
    (root / "custom_tools").mkdir()
    (root / "custom_tools" / "echo.py").write_text(_ECHO, encoding="utf-8")
    (root / "abt.yaml").write_text("name: p\npaths:\n  tools: custom_tools\n", encoding="utf-8")
    manifest = compile_manifest(root, live=False)
    seen: list[Path] = []

    def _capture(tools, import_failures, *, tools_dir, project_root):
        seen.append(tools_dir)
        return ManifestToolRegistry(tools, import_failures, tools_dir=tools_dir, packages_dir=project_root)

    # Another project is the active one, as when a caller scans a manifest for a root it did not activate.
    from abt.project import ProjectContext

    other = tmp_path / "other"
    other.mkdir()
    other_ctx = ProjectContext.from_root(other)
    monkeypatch.setattr("abt.project.active_project_context", lambda: other_ctx)
    monkeypatch.setattr(config_scanner, "default_tools_registry", _capture)
    monkeypatch.setattr(config_scanner, "get_package_root", lambda: Path("/tmp"))
    config_scanner.scan_agent_configs_from_manifest(manifest, project_root=root)
    assert seen == [(root / "custom_tools").absolute()]


def test_lookups_on_a_lazy_registry_see_every_tool_the_manifest_names(tmp_path: Path) -> None:
    registry, _ = _registry(tmp_path, {"echo.py": _ECHO})
    assert "echo" in registry
    assert "typo" not in registry
    assert len(registry) == 0  # nothing imported yet
    assert registry["echo"] is registry.get("echo")
    with pytest.raises(KeyError):
        registry["typo"]


def test_a_tool_added_after_compile_gets_a_recompile_hint(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import asyncio
    import logging

    registry, root = _registry(tmp_path, {"echo.py": _ECHO})
    resolver = ToolingResolver(
        tools_registry=registry, package_root=root, project_root=root, few_shots_dir=root / "few"
    )
    with caplog.at_level(logging.WARNING, logger="abt.runtime.tooling_resolver"):
        asyncio.run(resolver.aload_tools(["added_later"], agent_name="a", run_results_dir=root / "rr"))
    assert "run `abt compile`" in caplog.text


def test_a_failed_module_with_dynamically_built_tools_explains_any_missing_name(tmp_path: Path) -> None:
    from abt.runtime.tool_registry import ToolLoadFailure, ToolRegistry, declared_tool_names

    src = tmp_path / "dyn.py"
    src.write_text(
        "import missing_dependency\n"
        "from langchain_core.tools import StructuredTool\n"
        "for n in ('a', 'b'):\n"
        "    globals()[n] = StructuredTool.from_function(func=len, name=n, description='d')\n"
    )
    names = declared_tool_names([src])
    assert names == frozenset()  # the names are only known at run time

    registry = ToolRegistry()
    registry.load_errors.append(ToolLoadFailure(message="boom", tool_names=names))
    assert registry.failures_for("a") == ["boom"]
    assert registry.failures_for("anything_else") == ["boom"]


def test_manifest_import_errors_do_not_carry_the_absolute_project_path(tmp_path: Path) -> None:
    root = _project(tmp_path, tools=["echo"], files={"echo.py": _ECHO, "broken.py": _BROKEN})
    (failure,) = compile_manifest(root, live=False).tool_import_errors
    assert str(root) not in failure.message
    assert "tools/broken.py" in failure.message
