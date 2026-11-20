"""Data collection orchestration for docs generation."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.artifacts.models import JudgeAssertionRecord
from abt.infra.env import env_truthy
from abt.log import get_logger
from abt.runtime.agent_spec import ResourceRef

if TYPE_CHECKING:
    from abt.artifacts import AgentResource, WritableManifest

logger = get_logger(__name__)


def _retriever_docs_fields(rr: Any) -> dict[str, Any]:
    """Fields shared across the docs retriever payloads (agent-grain and standalone catalog)."""
    pt = getattr(rr, "prompt_transform", None) or ()
    pt_list = [str(x).strip() for x in pt if str(x).strip()]
    ptc = getattr(rr, "prompt_transform_config", None) or {}
    if not isinstance(ptc, dict):
        ptc = {}
    return {
        "prompt_transform": pt_list,
        "prompt_transform_config": dict(ptc),
    }


_MAX_TRANSFORMER_CFG_PREVIEW = 280


def _stringify_for_docs_preview(v: Any) -> str:
    if isinstance(v, (dict, list)):
        try:
            s = json.dumps(v, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            s = repr(v)
    else:
        s = str(v)
    if len(s) > _MAX_TRANSFORMER_CFG_PREVIEW:
        return s[:_MAX_TRANSFORMER_CFG_PREVIEW] + "…"
    return s


def _transformer_config_for_docs(cfg: Any) -> dict[str, str]:
    """Flatten transformer ``config`` for static docs (no internal ``_*`` keys)."""
    if not isinstance(cfg, dict) or not cfg:
        return {}
    out: dict[str, str] = {}
    for k in sorted(cfg.keys(), key=lambda x: str(x)):
        ks = str(k)
        if ks.startswith("_"):
            continue
        out[ks] = _stringify_for_docs_preview(cfg[k])
    return out


def _transformer_docs_fields(tr: Any, *, prompts: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fields shared across the docs transformer payloads.

    Standalone ``TransformerResource`` (agent-grain, ``transformers/*.yaml``) carries either a
    raw ``prompt_ref`` name — ``prompt_template`` here is resolved from *prompts* (the manifest's
    compiled-prompt catalog) when available, mirroring the runtime resolution in
    :mod:`abt.exposures.firing` — or an inline ``system_prompt``, used as-is.
    """
    pref = getattr(tr, "prompt_ref", None)
    tmpl = getattr(tr, "system_prompt", None) or getattr(tr, "prompt_template", None)
    if not tmpl and pref and prompts:
        prompt = prompts.get(pref)
        if prompt is not None:
            tmpl = (getattr(prompt, "compiled_content", "") or getattr(prompt, "content", "") or "").strip() or None
    mid = getattr(tr, "model_id", None)
    temp = getattr(tr, "temperature", None)
    raw_cfg = getattr(tr, "config", None) or {}
    if not isinstance(raw_cfg, dict):
        raw_cfg = {}
    return {
        "prompt_ref": pref if pref else None,
        "prompt_template": tmpl if tmpl else None,
        "model_id": mid if mid else None,
        "temperature": temp,
        "config": _transformer_config_for_docs(raw_cfg),
    }


_CHECK_WORDING = {
    "contains": "contains {!r}",
    "not_contains": "does not contain {!r}",
    "matches": "matches /{}/",
    "json_schema": "matches the JSON schema {}",
    "python": "python `{}`",
    "called": "called {}",
    "not_called": "did not call {}",
    "max_tokens": "used at most {} tokens",
    "max_seconds": "took at most {}s",
}


def _assertion_ui_payload(a: JudgeAssertionRecord) -> dict[str, Any]:
    judged = a.type in ("says", "golden")
    summary = a.criteria if judged else _CHECK_WORDING.get(a.type, "{}").format(a.value)
    return {
        "type": a.type,
        "judged": judged,
        "summary": summary,
        "criteria": a.criteria,
        "model_id": a.model_id,
        "temperature": a.temperature,
        "value": a.value,
    }


def _skill_candidates(norm: str, skills_by_path: dict[str, dict]) -> list[dict]:
    """Resolve skill dicts for one path pattern.

    Exact path match (with/without trailing slash) wins. Prefix expansion applies
    only to skills-root paths (ending with ``/skills``), matching the runtime
    behaviour of :func:`~abt.skills.paths.normalize_skill_sources`.
    """
    key = norm if norm in skills_by_path else (norm + "/") if (norm + "/") in skills_by_path else None
    if key is not None:
        return [skills_by_path[key]]
    norm_no_slash = norm.rstrip("/")
    if norm_no_slash.endswith("/skills"):
        prefix = norm_no_slash + "/"
        return [s for s in skills_by_path.values() if s["path"].startswith(prefix)]
    return []


def _resolve_agent_skill_blocks(skill_paths: list[str], skills_by_path: dict[str, dict]) -> list[dict]:
    seen: set[str] = set()
    result: list[dict] = []
    for sp in skill_paths:
        if not sp.startswith("/"):
            sp = f"/{sp}"
        norm = sp.rstrip("/")
        for s in _skill_candidates(norm, skills_by_path):
            p = s.get("path", "")
            if p not in seen:
                seen.add(p)
                result.append(s)
    return result


def _collect_middleware_catalog(project_root: Path | None) -> list[dict[str, Any]]:
    """Auto-generate middleware reference from the registry."""
    if project_root is None:
        return []
    try:
        from abt.middleware.registry import all_middleware_names, describe_middleware

        providers_dir = project_root / "middlewares"
        names = sorted(all_middleware_names(providers_dir=providers_dir))
    except Exception:
        logger.warning("docs: could not load middleware registry", exc_info=True)
        return []

    rows: list[dict[str, Any]] = []
    for name in names:
        described = describe_middleware(name, providers_dir=providers_dir)
        ordering = {k: v for k, v in described["ordering"].items() if v}
        rows.append(
            {
                "name": name,
                "source": described["source"],
                "config_keys": described["config_keys"],
                "ordering": ordering,
            }
        )
    return rows


def _collect_python_tools_docs(tools_dir: Path) -> list[dict[str, Any]]:
    """LangChain ``@tool`` definitions from ``tools/*.py`` for the docs catalog."""
    from abt.runtime.base import discover_tools

    if not tools_dir.is_dir():
        return []
    try:
        discovered = discover_tools(tools_dir)
    except Exception:
        logger.warning("docs: could not load Python tools from %s", tools_dir, exc_info=True)
        return []

    import inspect

    rows: list[dict[str, Any]] = []
    for name in sorted(discovered):
        obj = discovered[name]
        desc = getattr(obj, "description", None) or ""
        source_code: str | None = None
        source_file: str | None = None
        if not env_truthy("ABT_DOCS_OMIT_TOOL_SOURCE_CODE"):
            try:
                fn = getattr(obj, "func", None) or obj
                source_code = inspect.getsource(fn)
                src_file = inspect.getfile(fn)
                source_file = Path(src_file).name
            except (OSError, TypeError):
                pass
        row: dict[str, Any] = {"name": name, "description": str(desc).strip()}
        if source_code:
            row["source_code"] = source_code
        if source_file:
            row["source_file"] = source_file
        rows.append(row)
    return rows


def _workflow_trigger_row(trigger_ref: ResourceRef | None, triggers: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve a workflow's ``trigger:`` ref against ``manifest.triggers`` for the docs catalog.

    A workflow's ``trigger:`` accepts the same bare-string-or-bound-mapping shape as
    ``sources:``/``exposures:``, including ``vars``.
    """
    if trigger_ref is None:
        return None
    tr = triggers.get(trigger_ref.ref)
    if tr is None:
        return {"ref": trigger_ref.ref, "vars": dict(trigger_ref.vars), "found": False}
    return {
        "ref": trigger_ref.ref,
        "vars": dict(trigger_ref.vars),
        "found": True,
        "type": tr.type,
        "description": tr.description,
        "enabled": bool(tr.enabled),
        "tags": list(tr.tags),
        "credentials": tr.credentials_ns or "",
        "config_keys": sorted(tr.config.keys()) if isinstance(tr.config, dict) else [],
    }


#: Preview length for a prompt workflow node's content shown in the Lineage detail panel —
#: matches the context/skill catalogue rows' own preview truncation convention.
_PROMPT_NODE_PREVIEW_LEN = 400


def _workflow_node_detail(name: str, kind: str, *, manifest: WritableManifest) -> dict[str, Any]:
    """Per-kind metadata for one workflow node, so the Lineage detail panel can show a source's
    /exposure's real type + credentials, or a prompt node's own content preview and whether it's
    a static prompt or one templated with ``{{ var(...) }}``/``{{ upstream(...) }}``/etc. — since
    sources, prompts and exposures live on workflow nodes rather than agent frontmatter, so this
    dict (not ``AgentResource``) is the only place the Lineage tab can read this from.
    """
    if kind == "source":
        src = manifest.sources.get(name)
        if src is None:
            return {}
        return {"type": src.type, "credentials": src.credentials_ns or ""}
    if kind == "exposure":
        exp = manifest.exposures.get(name)
        if exp is None:
            return {}
        return {"type": exp.type, "credentials": exp.credentials_ns or ""}
    if kind == "prompt":
        from abt.context.jinja_refs import template_has_jinja_markup

        pr = manifest.prompts.get(name)
        if pr is None:
            return {}
        content = pr.compiled_content or pr.content or ""
        return {
            "is_templated": template_has_jinja_markup(content),
            "content_preview": content[:_PROMPT_NODE_PREVIEW_LEN],
        }
    return {}


def _workflow_doc(
    workflow: Any, *, triggers: dict[str, Any], node_kinds: dict[str, str], manifest: WritableManifest
) -> dict[str, Any]:
    """Serialize one ``WorkflowResource`` for the docs Lineage tab.

    ``agents`` is the workflow's member list, filtered to real agent nodes only (via
    *node_kinds*, see :func:`~abt.workflows.resolve_workflow_node_kinds`) — source/prompt/
    exposure nodes have no ``manifest.agents`` record to render as an agent card. ``nodes`` is
    the full node list (every name in the workflow's edges, agents included) tagged with its
    ``kind`` plus kind-specific detail (:func:`_workflow_node_detail`), so the JS can render the
    complete dataflow graph — including a non-agent node's own detail panel — without a second
    round trip through ``manifest.sources``/``exposures``/``prompts``. ``edges`` is the
    workflow's full topology (:func:`~abt.workflows.workflow_agent_edge_branches`), the same
    shape ``abt graph`` renders for a single workflow, plus ``branch``/``label`` so the graph
    can draw a conditional edge group as a decision node rather than an ambiguous fan-out. The
    Lineage tab groups agents by the workflow(s) they belong to and drops any agent absent from
    every workflow's member list.
    """
    from abt.workflows import workflow_agent_edge_branches, workflow_agent_names

    all_names = list(workflow_agent_names(workflow))
    return {
        "name": workflow.name,
        "description": workflow.description,
        "trigger": _workflow_trigger_row(workflow.trigger, triggers),
        "agents": [n for n in all_names if node_kinds.get(n, "agent") == "agent"],
        "nodes": [
            {
                "name": n,
                "kind": node_kinds.get(n, "agent"),
                **_workflow_node_detail(n, node_kinds.get(n, "agent"), manifest=manifest),
            }
            for n in all_names
        ],
        "edges": [
            {"source": s, "target": t, "branch": branch, "label": label}
            for s, t, branch, label in workflow_agent_edge_branches(workflow)
        ],
    }


def _build_workflows_docs(manifest: WritableManifest) -> list[dict[str, Any]]:
    from abt.workflows import resolve_workflow_node_kinds

    known_agents = set(manifest.agents)
    known_sources = set(manifest.sources)
    known_prompts = set(manifest.prompts)
    known_exposures = set(manifest.exposures)
    return [
        _workflow_doc(
            p,
            triggers=manifest.triggers,
            node_kinds=resolve_workflow_node_kinds(
                p,
                known_agents=known_agents,
                known_sources=known_sources,
                known_prompts=known_prompts,
                known_exposures=known_exposures,
            ),
            manifest=manifest,
        )
        for _, p in sorted(manifest.workflows.items())
    ]


def _build_agent_workflow_memberships(manifest: WritableManifest) -> dict[str, list[dict[str, Any]]]:
    """Workflow-relative position for every agent.

    Order comes only from ``workflows/*.yaml``; ``activates``/``child_map`` are tool-delegation edges
    ("is a tool I may call"), not execution order. So this is derived
    from the same :func:`~abt.workflows.workflow_agent_names`/:func:`~abt.workflows.
    workflow_agent_edges` walk the Lineage tab uses: for each workflow an agent
    belongs to, its 1-based step position in declaration order plus its direct
    predecessors/successors within that workflow only.

    An agent absent from every workflow (e.g. a pure tool-delegation leaf) gets an empty list —
    the Catalog tab renders that as "not part of any workflow" rather than a dangling
    reference to the deleted fields.
    """
    from abt.workflows import resolve_workflow_node_kinds, workflow_agent_edges, workflow_agent_names

    known_agents = set(manifest.agents)
    known_sources = set(manifest.sources)
    known_prompts = set(manifest.prompts)
    known_exposures = set(manifest.exposures)
    memberships: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for workflow_name, workflow in sorted(manifest.workflows.items()):
        node_kinds = resolve_workflow_node_kinds(
            workflow,
            known_agents=known_agents,
            known_sources=known_sources,
            known_prompts=known_prompts,
            known_exposures=known_exposures,
        )
        agents = [n for n in workflow_agent_names(workflow) if node_kinds.get(n, "agent") == "agent"]
        predecessors: dict[str, list[str]] = defaultdict(list)
        successors: dict[str, list[str]] = defaultdict(list)
        for source, target in workflow_agent_edges(workflow):
            successors[source].append(target)
            predecessors[target].append(source)
        for step, agent_name in enumerate(agents, start=1):
            memberships[agent_name].append(
                {
                    "workflow": workflow_name,
                    "step": step,
                    "predecessors": sorted(set(predecessors.get(agent_name, ()))),
                    "successors": sorted(set(successors.get(agent_name, ()))),
                }
            )
    return memberships


def _handler_display_path(file_path: Path | str, module_path: str, project_root: Path | None) -> str:
    """A path that is safe to publish: project-relative, or the module's own path for installed code.

    A built-in handler lives wherever abt is installed, and the generated page is shared, so its
    absolute location (home directory, build directory) must not end up in it.
    """
    path = Path(file_path)
    if not path.is_absolute():
        return path.as_posix()
    if project_root is not None:
        try:
            return path.relative_to(project_root.resolve()).as_posix()
        except ValueError:
            pass
    return module_path.replace(".", "/") + ".py"


def _handler_docs(manifest: WritableManifest, project_root: Path | None = None) -> list[dict[str, Any]]:
    """Serialize manifest.handlers into the catalog payload.

    Reverse use-site metadata is not emitted; agent catalog rows carry
    their own ``on_success`` / ``on_failure`` lists, and the Handlers tab
    surfaces description + ``__init__`` signature only.
    """
    handlers = manifest.handlers
    if not handlers:
        return []
    return [
        {
            "class_name": h.class_name,
            "module_path": h.module_path,
            "file_path": _handler_display_path(h.file_path, h.module_path, project_root),
            "is_async_run": h.is_async_run,
            "init_signature": [p.model_dump() for p in (h.init_signature or [])],
            "description": h.description,
        }
        for h in sorted(handlers.values(), key=lambda x: x.class_name)
    ]


def _build_agent_lookup_tables(
    manifest: WritableManifest,
) -> tuple[dict[str, list[dict]], dict[str, set[str]], dict[str, set[str]]]:
    """Pre-index test cases, used-context names, and MCP usage per agent."""
    tests_by_agent: dict[str, list[dict]] = defaultdict(list)
    for ts in manifest.test_suites:
        for tc in ts.tests:
            tests_by_agent[ts.agent].append(
                {
                    "name": tc.name,
                    "prompt": tc.prompt,
                    "assertions": [_assertion_ui_payload(a) for a in tc.assertions],
                }
            )

    context_names_by_agent: dict[str, set[str]] = defaultdict(set)
    agent_prefix = "agent:"
    for c in manifest.contexts:
        for user in c.used_by or ():
            if user.startswith(agent_prefix):
                context_names_by_agent[user.removeprefix(agent_prefix)].add(c.name)

    mcp_used_by: dict[str, set[str]] = defaultdict(set)
    for agent_name, ar in manifest.agents.items():
        for tool in ar.tools:
            if "__" in tool:
                src, _, _ = tool.partition("__")
                mcp_used_by[src].add(agent_name)

    return tests_by_agent, context_names_by_agent, mcp_used_by


def _make_agent_doc(
    manifest: WritableManifest,
    default_model: str | None,
    ar: AgentResource,
    *,
    skills_by_path: dict[str, dict],
    tests_by_agent: dict[str, list[dict]],
    context_names_by_agent: dict[str, set[str]],
    approvals_catalog: dict[str, dict[str, Any]],
    project_default_resource_name: str | None,
    workflow_memberships_by_agent: dict[str, list[dict[str, Any]]],
    is_subagent: bool = False,
) -> dict:
    few_shots_docs = [{"label": f"Trajectory {i + 1}", "content": c} for i, c in enumerate(ar.few_shots) if c]

    return {
        "name": ar.name,
        "description": ar.description,
        "model": ar.model_id or default_model,
        "temperature": ar.temperature,
        "tools": ar.tools,
        "tags": list(ar.tags),
        "meta": dict(ar.meta),
        "is_subagent": is_subagent,
        "activates": [entry.name for entry in ar.activates or ()],
        "workflow_memberships": workflow_memberships_by_agent.get(ar.name, []),
        "skills": _resolve_agent_skill_blocks(ar.skills, skills_by_path),
        "few_shots": few_shots_docs,
        "system_prompt": ar.system_prompt,
        "source_file": ar.source_path.replace("\\", "/"),
        "origin": getattr(ar, "origin", "local"),
        "tests": list(tests_by_agent.get(ar.name, ())),
        "used_context": sorted(context_names_by_agent.get(ar.name, ())),
        "on_success": [r.model_dump() for r in ar.on_success],
        "on_failure": [r.model_dump() for r in ar.on_failure],
        "retrievers": [
            _retriever_row(ref.ref, manifest.retrievers[ref.ref])
            for ref in ar.retrievers
            if ref.ref in manifest.retrievers
        ],
        "transformers": [
            _transformer_row(ref.ref, manifest.transformers[ref.ref], prompts=manifest.prompts)
            for ref in ar.transformers
            if ref.ref in manifest.transformers
        ],
        "checkpoint": ar.checkpoint.model_dump(exclude_defaults=True) if ar.checkpoint else None,
        "approvals": _agent_approvals_row(
            ar,
            approvals_catalog=approvals_catalog,
            project_default_resource_name=project_default_resource_name,
        ),
    }


def _build_subagent_names(manifest: WritableManifest) -> set[str]:
    """Every agent name that appears in ANY other agent's ``subagents:`` (``activates``) list.

    Drives the docs UI's node coloring: a "subagent" here is an agent some other agent may
    call as a tool-delegation target, unrelated to workflow position — an agent can be both a
    workflow member and someone's subagent at once.
    """
    names: set[str] = set()
    for ar in manifest.agents.values():
        for entry in ar.activates or ():
            names.add(entry.name)
    return names


def _build_agents_docs(
    manifest: WritableManifest,
    default_model: str | None,
    *,
    skills_by_path: dict[str, dict],
    tests_by_agent: dict[str, list[dict]],
    context_names_by_agent: dict[str, set[str]],
    approvals_catalog: dict[str, dict[str, Any]],
    project_default_resource_name: str | None,
) -> list[dict]:
    workflow_memberships_by_agent = _build_agent_workflow_memberships(manifest)
    subagent_names = _build_subagent_names(manifest)
    return [
        _make_agent_doc(
            manifest,
            default_model,
            ar,
            skills_by_path=skills_by_path,
            tests_by_agent=tests_by_agent,
            context_names_by_agent=context_names_by_agent,
            approvals_catalog=approvals_catalog,
            project_default_resource_name=project_default_resource_name,
            workflow_memberships_by_agent=workflow_memberships_by_agent,
            is_subagent=ar.name in subagent_names,
        )
        for ar in sorted(manifest.agents.values(), key=lambda a: a.name)
    ]


def _build_mcps_docs(manifest: WritableManifest, *, mcp_used_by: dict[str, set[str]]) -> list[dict]:
    return [
        {
            "name": m.name,
            "url": m.url,
            "transport": m.transport,
            "tools": [{"name": tool.name, "description": tool.description} for tool in m.tools],
            "used_by": sorted(mcp_used_by.get(m.name, ())),
        }
        for m in manifest.mcps
    ]


def _retriever_row(name: str, rr: Any) -> dict[str, Any]:
    return {
        "name": name,
        "type": rr.type,
        "credentials": rr.credentials_ns or "",
        "query_override": getattr(rr, "query_template", None) or getattr(rr, "query", None),
        **_retriever_docs_fields(rr),
    }


def _transformer_row(name: str, tr: Any, *, prompts: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "type": tr.type,
        "credentials": tr.credentials_ns or "",
        **_transformer_docs_fields(tr, prompts=prompts),
    }


def _resolve_approvals_catalog(manifest: WritableManifest) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Resolve the compiled project-level approvals catalog once so the Workflows tab can
    surface the resource *type* (slack/jira/...) next to its name.
    """
    approvals_catalog: dict[str, dict[str, Any]] = {}
    project_approvals_block: dict[str, Any] = manifest.project_config.approvals or {}
    resources = project_approvals_block.get("resources") if isinstance(project_approvals_block, dict) else None
    if isinstance(resources, dict):
        for res_name, res_cfg in resources.items():
            if not isinstance(res_cfg, dict):
                continue
            approvals_catalog[str(res_name)] = {
                "name": str(res_name),
                "type": str(res_cfg.get("type") or ""),
                "allowed_approvers": res_cfg.get("allowed_approvers") or {},
            }
    return approvals_catalog, project_approvals_block


def _agent_approvals_row(
    ar: AgentResource,
    *,
    approvals_catalog: dict[str, dict[str, Any]],
    project_default_resource_name: str | None,
) -> dict[str, Any]:
    """Docs view of an agent's own ``approvals:`` block (entry-agent-only at run time).

    An agent with an ``approvals:`` block is gated at runtime even if ``use`` is omitted
    (it falls back to ``approvals.default`` in ``abt.yaml``) — render the row as present so
    the catalog matches runtime behavior.
    """
    block = ar.approvals
    if block is None:
        return {"present": False}
    use = block.get("use") or project_default_resource_name
    resource = approvals_catalog.get(use or "", {})
    return {
        "present": True,
        "resource_name": use or "",
        "resource_type": resource.get("type", ""),
        "bypass": block.get("bypass"),
        "options": dict(block.get("options") or {}),
        "allowed_approvers": block.get("allowed_approvers") or resource.get("allowed_approvers") or {},
    }


def _build_contexts_docs(manifest: WritableManifest) -> list[dict]:
    return [
        {
            "name": c.name,
            "provider": c.provider,
            "source": c.source,
            "content_preview": (c.content[:2000] + "…") if len(c.content) > 2000 else c.content,
            "used_by": list(c.used_by),
        }
        for c in sorted(manifest.contexts, key=lambda x: x.name)
    ]


def _resolve_python_tools_docs(project_root: Path | None) -> list[dict[str, Any]]:
    if project_root is None or env_truthy("ABT_DOCS_SKIP_PYTHON_TOOLS"):
        return []
    from abt.project import ProjectContext

    ctx = ProjectContext.from_root(project_root)
    return _collect_python_tools_docs(ctx.tools_dir)


def build_data_from_manifest(
    manifest: WritableManifest,
    *,
    project_root: Path | None = None,
) -> dict:
    """Convert a ``WritableManifest`` into the JSON payload the docs HTML expects.

    Each agent includes ``workflow_memberships`` — its position within every ``workflows/*.yaml``
    workflow it belongs to (1-based ``step``, plus ``predecessors``/``successors`` within that
    workflow only), derived from :func:`~abt.workflows.workflow_agent_names`/:func:`~abt.
    workflows.workflow_agent_edges`. An agent absent from every workflow gets an
    empty list — the Catalog tab renders that as "not part of any workflow".

    ``workflows`` is a separate, ``workflows/*.yaml``-derived payload: one row per
    ``WorkflowResource`` with its member agent names and agent-to-agent edges (see
    ``_workflow_doc``). The Lineage tab (docs site) groups agents by the workflow(s) they
    belong to and drops any agent that belongs to zero workflows, rather than rendering it as
    a floating node.

    Docs generation reads from the compiled artifact, not from raw source files.

    When *project_root* is set, ``python_tools`` lists LangChain ``@tool`` callables
    discovered under ``paths.tools`` (same as runtime: modules are imported). Set env
    ``ABT_DOCS_SKIP_PYTHON_TOOLS=1`` to skip importing ``tools/*.py`` while still building
    the rest of the catalog. Set ``ABT_DOCS_OMIT_TOOL_SOURCE_CODE=1`` to list tools with
    descriptions but omit embedded ``source_code`` / ``source_file`` (smaller JSON/HTML).

    If *project_root* is omitted, ``python_tools`` is empty.

    Sources, exposures, retrievers, and transformers are owned by the agent that declares
    them and are surfaced directly on each ``agents[]`` row.
    """
    default_model = manifest.metadata.default_model
    skills_list = [s.model_dump() for s in manifest.skills]
    skills_by_path: dict[str, dict] = {s["path"]: s for s in skills_list}

    tests_by_agent, context_names_by_agent, mcp_used_by = _build_agent_lookup_tables(manifest)

    approvals_catalog, project_approvals_block = _resolve_approvals_catalog(manifest)
    project_default_resource_name: str | None = (
        project_approvals_block.get("default") if isinstance(project_approvals_block, dict) else None
    )
    if not isinstance(project_default_resource_name, str):
        project_default_resource_name = None

    agents_docs = _build_agents_docs(
        manifest,
        default_model,
        skills_by_path=skills_by_path,
        tests_by_agent=tests_by_agent,
        context_names_by_agent=context_names_by_agent,
        approvals_catalog=approvals_catalog,
        project_default_resource_name=project_default_resource_name,
    )

    skills_sorted = sorted(
        skills_list,
        key=lambda s: (s.get("source", "") != "local", s.get("source", ""), s.get("name", "").lower()),
    )

    mcps_docs = _build_mcps_docs(manifest, mcp_used_by=mcp_used_by)

    all_tags = sorted({tag for ar in manifest.agents.values() for tag in ar.tags})

    contexts_docs = _build_contexts_docs(manifest)
    handlers_docs = _handler_docs(manifest, project_root)
    python_tools_docs = _resolve_python_tools_docs(project_root)

    test_case_total = sum(len(a.get("tests") or []) for a in agents_docs)

    middleware_docs = _collect_middleware_catalog(project_root)
    workflows_docs = _build_workflows_docs(manifest)

    return {
        "generated_at": manifest.metadata.generated_at,
        "abt_version": manifest.metadata.abt_version,
        "project_name": manifest.metadata.project_name,
        "test_case_total": test_case_total,
        "agents": agents_docs,
        "workflows": workflows_docs,
        "all_tags": all_tags,
        "skills": skills_sorted,
        "mcps": mcps_docs,
        "python_tools": python_tools_docs,
        "middleware": middleware_docs,
        "contexts": contexts_docs,
        "handlers": handlers_docs,
        "approvals_catalog": approvals_catalog,
    }
