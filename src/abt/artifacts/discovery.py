"""Agent manifest discovery from markdown files under ``paths.agents``."""

from __future__ import annotations

import difflib
import graphlib
from collections.abc import Iterable
from pathlib import Path

from pydantic import ValidationError

from abt.exceptions import ManifestError
from abt.infra.ignore import filter_discovered_paths
from abt.infra.module_loader import load_module_from_path
from abt.infra.yaml.frontmatter import split_yaml_frontmatter, strip_html_comments
from abt.log import get_logger
from abt.runtime.agent_definitions import extract_agents_from_module
from abt.runtime.agent_node import ActivatesEntry, AgentNode
from abt.runtime.agent_spec import AGENT_APPROVALS_KEYS

logger = get_logger(__name__)

#: Every ``AgentNode`` field, under the key YAML uses for it (``subagents`` for ``activates``).
_NODE_KEYS = frozenset(
    field.validation_alias if isinstance(field.validation_alias, str) else name
    for name, field in AgentNode.model_fields.items()
)


def _describe_unknown_keys(keys: list[str], *, known: Iterable[str], prefix: str = "frontmatter") -> str:
    candidates = sorted(known)
    named = []
    for key in keys:
        close = difflib.get_close_matches(key, candidates, n=1)
        named.append(f"{key!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
    noun = "key" if len(keys) == 1 else "keys"
    return f"unknown {prefix} {noun} {', '.join(named)}"


class AgentDiscovery:
    """Discover agent nodes from disk and validate dependency graph constraints."""

    def __init__(self, *, agents_dir: Path, base_dir: Path):
        self.agents_dir = agents_dir
        self.base_dir = base_dir
        self.nodes: dict[str, AgentNode] = {}
        self.skipped_files: list[tuple[Path, str]] = []
        self.unknown_keys: list[tuple[Path, str]] = []

    def discover(self) -> dict[str, AgentNode]:
        """Scan ``agents/**/*.md`` and ``agents/**/*.py`` and build the node registry.

        Raises :class:`ManifestError` if two files resolve to the same agent ``name``, a file's
        frontmatter is not valid YAML (reported at once, as ``E_AGENT_FRONTMATTER``), or any agent file is
        invalid (a missing ``description``, a field that fails validation, a frontmatter key the agent model
        does not read). Those invalid files are all named in one error.
        """
        nodes: dict[str, AgentNode] = {}
        if not self.agents_dir.exists():
            logger.warning("agents/ directory not found at %s — no agents registered", self.agents_dir)
            self.nodes = nodes
            return nodes

        md_paths = filter_discovered_paths(sorted(self.agents_dir.rglob("*.md")), self.base_dir)
        for md_path in md_paths:
            try:
                node = self._try_parse_agent_md(md_path)
            except ManifestError as exc:
                if exc.code in ("E_DUPLICATE_AGENT", "E_AGENT_FRONTMATTER"):
                    raise
                self.skipped_files.append((md_path, str(exc)))
                continue
            if node is None:
                continue
            self._register_discovered_node(nodes, node)

        py_paths = filter_discovered_paths(sorted(self.agents_dir.rglob("*.py")), self.base_dir)
        for py_path in py_paths:
            if py_path.name == "__init__.py" or py_path.name.startswith("_"):
                continue
            try:
                py_nodes = self._try_parse_agent_py(py_path)
            except ManifestError as exc:
                if exc.code == "E_DUPLICATE_AGENT":
                    raise
                self.skipped_files.append((py_path, str(exc)))
                continue
            for node in py_nodes:
                self._register_discovered_node(nodes, node)

        self._raise_on_invalid_files()
        self.merge_schema_properties(nodes)
        self.nodes = nodes
        return nodes

    def _raise_on_invalid_files(self) -> None:
        """Fail on every file the scan could not turn into a valid agent, naming each file and why."""
        problems = []
        for path, reason in [*self.skipped_files, *self.unknown_keys]:
            rel = str(path.relative_to(self.base_dir))
            # A Python agent's exception can carry the resolved path, which differs from *path* under a symlinked root.
            for spelling in (str(path), str(path.resolve())):
                reason = reason.replace(spelling, rel)
            problems.append(f"{rel}: {' '.join(reason.split())}")
        if problems:
            noun = "file" if len(problems) == 1 else "files"
            raise ManifestError(
                f"Invalid agent {noun}:\n" + "\n".join(f"  - {p}" for p in problems), code="E_AGENT_VALIDATION"
            )

    def merge_schema_properties(self, nodes: dict[str, AgentNode]) -> None:
        """Apply ``agents/*.yaml`` property overrides to discovered nodes.

        ``activates`` entries from schema YAML are **union-merged** into the
        node's existing dep list: entries already present in the ``.md``
        frontmatter take precedence on name conflicts; schema additions are
        appended for any new names.
        """
        from abt.testing.schema_loader import load_agent_schemas

        schema_data = load_agent_schemas(self.agents_dir)
        all_names = set(schema_data.property_overrides) | set(schema_data.activates_additions)
        if not all_names:
            return
        for agent_name in sorted(all_names):
            node = nodes.get(agent_name)
            if node is None:
                # Agent not in this (potentially selective) manifest — skip silently.
                continue
            overrides = schema_data.property_overrides.get(agent_name, {})
            payload = node.model_dump()
            if overrides:
                payload.update(overrides)
            try:
                if agent_name in schema_data.activates_additions:
                    schema_raw_deps = schema_data.activates_additions[agent_name]
                    # Normalise schema deps through AgentNode's coercion validator so
                    # that invalid shapes raise ManifestError rather than a raw
                    # pydantic ValidationError escaping to the caller.
                    _tmp = AgentNode.model_validate(
                        {
                            **{k: v for k, v in payload.items() if k != "activates"},
                            "subagents": schema_raw_deps,
                        }
                    )
                    schema_deps: list[ActivatesEntry] = list(_tmp.activates or [])
                    existing_dep_names = {d.name for d in (node.activates or [])}
                    new_deps = [d for d in schema_deps if d.name not in existing_dep_names]
                    if new_deps:
                        existing = list(node.activates or [])
                        payload["activates"] = [d.model_dump() for d in existing + new_deps]
                nodes[agent_name] = AgentNode.model_validate(payload)
            except ValidationError as exc:
                details = " | ".join(
                    f"{'.'.join(str(x) for x in err['loc']) or 'root'}: {err['msg']}" for err in exc.errors()
                )
                raise ManifestError(details, code="E_AGENT_VALIDATION") from exc

    def _register_discovered_node(self, nodes: dict[str, AgentNode], node: AgentNode) -> None:
        if node.name in nodes:
            first = nodes[node.name].source_path
            raise ManifestError(
                f"Duplicate agent name {node.name!r}: {node.source_path.relative_to(self.base_dir)} "
                f"(already defined in {first.relative_to(self.base_dir)})",
                code="E_DUPLICATE_AGENT",
            ) from None
        nodes[node.name] = node

    def validate_dag(self) -> None:
        """Validate that all dependencies exist and there are no cycles."""
        self._validate_refs_exist()
        self._validate_acyclic()
        self._validate_activation_access()

    def _try_parse_agent_md(self, md_path: Path) -> AgentNode | None:
        try:
            # utf-8-sig: Windows editors prefix a BOM, which would otherwise hide the opening ``---``.
            raw = md_path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ManifestError(
                f"not valid UTF-8 ({exc.reason} at byte {exc.start}); save the file as UTF-8", code="E_AGENT_VALIDATION"
            ) from exc
        split = split_yaml_frontmatter(raw)
        if split.has_closing_delimiter and not split.yaml_ok:
            # A dropped agent otherwise resurfaces as "delegates to unknown agent" in whoever uses it.
            rel = md_path.relative_to(self.base_dir)
            reason = (split.error or "").replace('"<unicode string>"', f'"{rel}"')
            raise ManifestError(f"{rel}: invalid YAML frontmatter: {reason}", code="E_AGENT_FRONTMATTER")
        if not split.has_closing_delimiter:
            if raw.startswith("---"):
                self.skipped_files.append((md_path, "invalid YAML frontmatter: missing closing '---'"))
            elif raw.lstrip().startswith("---"):
                self.skipped_files.append(
                    (md_path, "invalid YAML frontmatter: the opening '---' must be on the first line of the file")
                )
            return None

        data = split.data
        desc = data.get("description")
        if not isinstance(desc, str) or not desc.strip():
            reason = "missing or empty 'description' field"
            # A misspelt key is the usual cause, and the unknown-key check below never runs on a skipped file.
            misspelt = [
                str(k) for k in data if k not in _NODE_KEYS and difflib.get_close_matches(str(k), ["description"])
            ]
            if misspelt:
                reason += f"; {_describe_unknown_keys(misspelt, known=['description'])}"
            self.skipped_files.append((md_path, reason))
            return None

        frontmatter = dict(data)
        body = strip_html_comments(split.remainder).strip()
        from_file = {
            "system_prompt": body,
            "raw_system_prompt": body,
            # ``.absolute()`` (not ``.resolve()``) keeps these paths logical so they stay
            # relative_to the (also-logical) project root and follow git-sync symlink rotation.
            "agent_dir": md_path.parent.absolute(),
            "source_path": md_path.absolute(),
        }
        # The model ignores extra keys, so a typo such as ``tols:`` would otherwise vanish without a trace.
        unknown = sorted(str(key) for key in frontmatter if key not in _NODE_KEYS or key in from_file)
        frontmatter.update(from_file)

        raw_name = frontmatter.get("name")
        if raw_name is None or (isinstance(raw_name, str) and not raw_name.strip()):
            frontmatter["name"] = md_path.stem
        else:
            frontmatter["name"] = str(raw_name).strip()

        try:
            node = AgentNode.model_validate(frontmatter)
        except ValidationError as exc:
            details = " | ".join(
                f"{'.'.join(str(x) for x in err['loc']) or 'root'}: {err['msg']}" for err in exc.errors()
            )
            raise ManifestError(details, code="E_AGENT_VALIDATION") from exc

        # Raise early on duplicate names within the frontmatter list; they
        # are an authoring error and would produce duplicate graph edges.
        seen_names: set[str] = set()
        for dep in node.activates or []:
            if dep.name in seen_names:
                raise ManifestError(
                    f"Agent {frontmatter.get('name', md_path.stem)!r}: "
                    f"duplicate subagents entry for {dep.name!r} in frontmatter.",
                    code="E_AGENT_VALIDATION",
                )
            seen_names.add(dep.name)
        if unknown:
            detail = _describe_unknown_keys(unknown, known=_NODE_KEYS.difference(from_file))
            self.unknown_keys.append((md_path, detail))
        approvals_block = frontmatter.get("approvals")
        if isinstance(approvals_block, dict):
            unknown_approvals = sorted(str(key) for key in approvals_block if key not in AGENT_APPROVALS_KEYS)
            if unknown_approvals:
                detail = _describe_unknown_keys(unknown_approvals, known=AGENT_APPROVALS_KEYS, prefix="approvals block")
                self.unknown_keys.append((md_path, detail))
        return node

    def _try_parse_agent_py(self, py_path: Path) -> list[AgentNode]:
        try:
            module = load_module_from_path(py_path, module_kind="agent")
        except RuntimeError as exc:
            raise ManifestError(str(exc), code="E_AGENT_MODULE_LOAD") from exc

        try:
            return extract_agents_from_module(module, source_path=py_path)
        except ValidationError as exc:
            details = " | ".join(
                f"{'.'.join(str(x) for x in err['loc']) or 'root'}: {err['msg']}" for err in exc.errors()
            )
            raise ManifestError(details, code="E_AGENT_VALIDATION") from exc
        except ValueError as exc:
            raise ManifestError(str(exc), code="E_AGENT_VALIDATION") from exc

    def _validate_refs_exist(self) -> None:
        known = set(self.nodes)
        for node in self.nodes.values():
            for dep_name, _overrides in node.iter_activates_items():
                if dep_name not in known:
                    raise ManifestError(
                        f"Agent '{node.name}' delegates to unknown agent '{dep_name}'",
                        code="E_UNKNOWN_DEPENDENCY",
                    )

    def _validate_acyclic(self) -> None:
        graph = {
            name: [dep_name for dep_name, _ in node.iter_activates_items()] for name, node in sorted(self.nodes.items())
        }
        try:
            # Produces a full order when acyclic; cycle detection happens internally.
            list(graphlib.TopologicalSorter(graph).static_order())
        except graphlib.CycleError as exc:
            cycle_nodes = []
            if len(exc.args) > 1 and isinstance(exc.args[1], list):
                cycle_nodes = [str(node) for node in exc.args[1]]
            if cycle_nodes:
                cycle = " -> ".join(cycle_nodes)
                raise ManifestError(
                    f"Agent dependency cycle detected: {cycle}",
                    code="E_DEPENDENCY_CYCLE",
                ) from None
            raise ManifestError("Agent dependency cycle detected", code="E_DEPENDENCY_CYCLE") from None

    def _validate_activation_access(self) -> None:
        """Enforce dbt-style group-scoped access on activation edges.

        A target with ``access: private`` **and** a ``group`` may only be activated by
        agents sharing that group. ``protected``/``public`` targets, and ``private``
        targets with no group, are unrestricted (non-breaking for existing projects).

        """
        for node in self.nodes.values():
            for dep_name in self._iter_activation_targets(node):
                target = self.nodes.get(dep_name)
                if target is None:  # already handled by _validate_refs_exist / route checks
                    continue
                if target.access == "private" and target.group and node.group != target.group:
                    raise ManifestError(
                        f"Agent '{node.name}' (group={node.group!r}) delegates to private agent "
                        f"'{dep_name}' (group={target.group!r}). A private agent may only be "
                        f"delegated to by agents in the same group.",
                        code="E_ACTIVATION_ACCESS_DENIED",
                    )

    @staticmethod
    def _iter_activation_targets(node: AgentNode) -> set[str]:
        """All agent names ``node`` can hand control to — ``subagents:`` deps."""
        return {dep_name for dep_name, _ in node.iter_activates_items()}
