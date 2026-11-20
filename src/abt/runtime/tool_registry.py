"""Result of tool discovery: tools by name, plus the tool modules that failed to import."""

from __future__ import annotations

import ast
import inspect
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from abt.contracts.tools import PACKAGE_ORIGIN_PREFIX, PROJECT_TOOL_ORIGIN, ToolImportFailure, ToolResource
from abt.isolation import ISOLATION_METADATA_KEY
from abt.log import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ToolLoadFailure:
    message: str
    #: Tool names the failed source declares, read statically because its import never completed.
    #: Empty when they cannot be determined (unparsable file, tools built dynamically).
    tool_names: frozenset[str]


class ToolRegistry(dict[str, object]):
    """``name -> tool`` plus ``load_errors`` for modules that raised on import.

    One broken module must not take down agents that never use its tools, so discovery records
    the failure instead of raising. An agent that lists a tool the registry lacks then gets the
    import error (:class:`ToolModuleLoadError`) rather than a bare "unknown tool".
    """

    def __init__(self) -> None:
        super().__init__()
        self.load_errors: list[ToolLoadFailure] = []
        #: ``tool name -> (origin, file)`` of the module that exposed it, for the manifest's ``tools``.
        self.sources: dict[str, tuple[str, str]] = {}

    def import_failures(self, *, relative_to: Path | None = None) -> list[ToolImportFailure]:
        """The failures as manifest records; *relative_to* strips the project root from paths in the messages."""
        prefix = f"{relative_to}/" if relative_to is not None else ""
        return [
            ToolImportFailure(
                message=f.message.replace(prefix, "") if prefix else f.message, tool_names=sorted(f.tool_names)
            )
            for f in self.load_errors
        ]

    def record_load_error(self, exc: Exception, *, tool_names: frozenset[str]) -> None:
        logger.warning("Skipping tool module that failed to import: %s", exc)
        self.load_errors.append(ToolLoadFailure(message=str(exc), tool_names=tool_names))

    def add_module_tools(self, module: object, *, origin: str, file: str) -> None:
        """Register the ``BaseTool`` instances *module* exposes; a name already registered keeps its first source."""
        from langchain_core.tools import BaseTool

        for attr in vars(module).values():
            if isinstance(attr, BaseTool) and isinstance(attr.name, str) and attr.name.strip():
                # ``dict.__contains__``: a lazy registry's ``in`` also answers for tools it has not loaded yet.
                if not dict.__contains__(self, attr.name):
                    self[attr.name] = attr
                    self.sources[attr.name] = (origin, file)

    def failures_for(self, tool_name: str) -> list[str]:
        """Messages of the failures that can explain why *tool_name* is missing.

        A failure whose tool names are unknown could be hiding any tool, so it always counts; this
        keeps a misspelled name unrelated to a broken module on the plain "unknown tool" path.
        """
        return [f.message for f in self.load_errors if not f.tool_names or tool_name in f.tool_names]


class ManifestToolRegistry(ToolRegistry):
    """Registry backed by ``manifest.tools``: a tool's module is imported when the tool is first requested.

    The manifest records which module exposes each tool, so an agent pays only for the modules behind the
    tools it lists. Lookups (``get``, ``[]``, ``in``) see every tool the manifest names; iteration and ``len``
    see only the tools loaded so far.
    """

    def __init__(
        self,
        resources: Mapping[str, ToolResource],
        import_failures: Iterable[ToolImportFailure] = (),
        *,
        tools_dir: Path,
        packages_dir: Path,
    ) -> None:
        super().__init__()
        # Modules that failed at compile have no resource to load, so the manifest is the only place that knows why.
        self.load_errors.extend(ToolLoadFailure(f.message, frozenset(f.tool_names)) for f in import_failures)
        self._resources = resources
        self._tools_dir = tools_dir
        self._packages_dir = packages_dir
        self._attempted: set[tuple[str, str]] = set()
        # A module is marked attempted before it imports, so a concurrent request for its tools must wait.
        self._lock = threading.RLock()

    def uses_isolation(self, keys: Iterable[str]) -> bool:
        """Whether any of the named tools was compiled as ``@isolated_tool``."""
        return any((r := self._resources.get(k)) is not None and r.isolation is not None for k in keys)

    def get(self, key: str, default: object = None) -> object:
        self._ensure_loaded(key)
        return super().get(key, default)

    def __missing__(self, key: str) -> object:
        self._ensure_loaded(key)
        if super().__contains__(key):
            return super().__getitem__(key)
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return key in self._resources or super().__contains__(key)

    def _ensure_loaded(self, key: str) -> None:
        resource = self._resources.get(key)
        if resource is not None and not super().__contains__(key):
            with self._lock:
                self._load_module(resource.origin, resource.file)

    def _load_module(self, origin: str, file: str) -> None:
        if (origin, file) in self._attempted:
            return
        self._attempted.add((origin, file))
        from abt.infra.module_loader import load_module_from_path, load_package_tools_module

        if origin == PROJECT_TOOL_ORIGIN:
            tools_dir = self._tools_dir
        else:
            tools_dir = self._packages_dir / origin.removeprefix(PACKAGE_ORIGIN_PREFIX) / "tools"
        try:
            if file == "__init__.py":
                module = load_package_tools_module(tools_dir)
            else:
                module = load_module_from_path(tools_dir / file)
        except RuntimeError as exc:
            # The manifest names the tools this module exposes, so the failure is tied to exactly those.
            names = frozenset(n for n, r in self._resources.items() if (r.origin, r.file) == (origin, file))
            self.record_load_error(exc, tool_names=names)
            return
        # Staged, then published one tool at a time: `registry[name]` skips the lock for a tool that is present, so a
        # tool must never be present before it is wrapped, or a concurrent caller would run it in the host process.
        staged = ToolRegistry()
        staged.add_module_tools(module, origin=origin, file=file)
        for name, tool in staged.items():
            try:
                self._isolate_tool(name, tool, module, file=file)
            except Exception as exc:
                # A stale declaration or a missing uv hits that tool alone: its neighbours in the module still load.
                self.record_load_error(exc, tool_names=frozenset({name}))
                continue
            if not dict.__contains__(self, name):
                self[name] = tool
                self.sources[name] = (origin, file)

    def _isolate_tool(self, name: str, tool: object, module: ModuleType, *, file: str) -> None:
        from abt.packages.isolated_tools import tool_isolation, wrap_isolated_tool

        iso = tool_isolation(tool)
        resource = self._resources.get(name)  # absent when the tool was added after the last compile
        recorded = resource.isolation if resource is not None else None
        if iso is None and recorded is not None:
            # Dropping @isolated_tool would run the tool in the host process, past what compile validated.
            raise RuntimeError(
                f"tool {name!r} no longer declares @isolated_tool but was compiled as isolated; run `abt compile`"
            )
        if iso is None:
            return
        if file == "__init__.py":
            raise RuntimeError(f"@isolated_tool is not supported for tool {name!r} loaded from {file}")
        if recorded != iso:
            # The manifest is what compile validated; running a different declaration would bypass that.
            raise RuntimeError(
                f"tool {name!r} changed its @isolated_tool declaration since the last compile; run `abt compile`"
            )
        # Lexical, like every tool path: a git-sync worktree rotation stays visible to a long dispatch.
        wrap_isolated_tool(tool, iso, module_file=Path(inspect.getfile(module)).absolute())


def build_tool_resources(registry: ToolRegistry) -> dict[str, ToolResource]:
    """Manifest records for every tool *registry* discovered.

    Raises ``CompilationError`` (``E_ISOLATED_TOOL``) when an ``@isolated_tool`` cannot run out of process:
    that is an authoring error, so it fails every compile.
    """
    from abt.packages.isolated_tools import tool_isolation, validate_isolated_tool

    out: dict[str, ToolResource] = {}
    problems: list[str] = []
    for name, tool in sorted(registry.items()):
        origin, file = registry.sources[name]
        metadata = getattr(tool, "metadata", None) or {}
        isolation = None
        if ISOLATION_METADATA_KEY in metadata:
            issues = validate_isolated_tool(tool)
            if file == "__init__.py":
                # The runtime cannot load a package's __init__ module in a worker (relative imports).
                issues.append("tools exposed by a package's __init__.py cannot be isolated yet")
            if issues:
                problems.extend(f"  - tool {name!r} ({origin}/{file}): {issue}" for issue in issues)
                continue
            isolation = tool_isolation(tool)
        out[name] = ToolResource(
            name=name,
            description=str(getattr(tool, "description", "") or "").strip(),
            args_schema=_args_schema(tool),
            origin=origin,
            file=file,
            isolation=isolation,
        )
    if problems:
        from abt.exceptions import CompilationError

        raise CompilationError("Invalid @isolated_tool tools:\n" + "\n".join(problems), code="E_ISOLATED_TOOL")
    return out


def _args_schema(tool: Any) -> dict[str, Any]:
    # An argument type pydantic can't render as JSON Schema must not fail the compile: the tool works at
    # run time without a schema, so it still belongs in the manifest.
    for render in (lambda: tool.get_input_jsonschema(), lambda: tool.args):
        try:
            return dict(render())
        except Exception as exc:  # pydantic raises several unrelated error types here
            logger.debug("No JSON Schema for tool %r: %s", getattr(tool, "name", tool), exc)
    return {}


def declared_tool_names(paths: Iterable[Path]) -> frozenset[str]:
    """Best-effort names of tools declared in *paths*, read without importing them.

    Covers ``@tool`` functions, ``name="..."`` keywords and ``name = "..."`` class attributes. Returns an
    empty set (unknown) when any source cannot be parsed, since the tools it declares would go unseen.
    """
    names: set[str] = set()
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return frozenset()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for dec in node.decorator_list:
                    if _decorator_is_tool(dec):
                        names.add(node.name)
                        names.update(_explicit_tool_name(dec))
            elif isinstance(node, ast.Call):
                names.update(_name_keyword(node))
            elif isinstance(node, ast.ClassDef):
                names.update(_class_name_attribute(node))
    return frozenset(names)


#: Decorators that make a tool: LangChain's ``tool``, and abt's ``isolated_tool`` (which makes one itself).
_TOOL_DECORATORS = frozenset({"tool", "isolated_tool"})


def _decorator_is_tool(dec: ast.expr) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    return (isinstance(target, ast.Name) and target.id in _TOOL_DECORATORS) or (
        isinstance(target, ast.Attribute) and target.attr in _TOOL_DECORATORS
    )


def _explicit_tool_name(dec: ast.expr) -> list[str]:
    """``@tool("name")`` positional form; the ``name=`` keyword form is picked up by :func:`_name_keyword`."""
    if isinstance(dec, ast.Call) and dec.args:
        first = dec.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return [first.value]
    return []


def _name_keyword(call: ast.Call) -> list[str]:
    return [
        kw.value.value
        for kw in call.keywords
        if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str)
    ]


def _class_name_attribute(cls: ast.ClassDef) -> list[str]:
    out: list[str] = []
    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if (
            any(isinstance(t, ast.Name) and t.id == "name" for t in targets)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            out.append(value.value)
    return out


class ToolModuleLoadError(RuntimeError):
    """An agent lists a tool that is missing because the module defining it failed to import."""

    def __init__(self, *, agent_name: str, tool_name: str, load_errors: list[str]) -> None:
        self.agent_name = agent_name
        self.tool_name = tool_name
        details = "\n".join(load_errors)
        super().__init__(
            f"Agent {agent_name!r} lists tool {tool_name!r}, which is not loaded: "
            f"a tool module failed to import.\n{details}"
        )


__all__ = [
    "ManifestToolRegistry",
    "ToolLoadFailure",
    "ToolModuleLoadError",
    "ToolRegistry",
    "build_tool_resources",
    "declared_tool_names",
]
