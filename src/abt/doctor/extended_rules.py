"""Additional static doctor rules (registered via static_rules.py)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from abt.artifacts.compile_workflow import resource_to_node
from abt.doctor.models import DoctorFinding
from abt.doctor.registry import DoctorRuleContext

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource

_HIGH_TEMP_WITH_TOOLS = 0.8

# Current Claude models follow the system prompt closely, so emphasis written to defeat older models'
# under-triggering now over-triggers. One shouted word is normal; a pile of them is the pattern.
_EMPHATIC_WORDS = re.compile(r"\b(?:CRITICAL|MUST|ALWAYS|NEVER|IMPORTANT|REQUIRED)\b")
_EMPHATIC_WORDS_THRESHOLD = 3
_OVERTRIGGER_PHRASES = ("if in doubt, use", "when in doubt, use")

# Claude 4.6 deprecates ``thinking.budget_tokens`` and 4.7+ rejects it, but Claude 4.5 and earlier have no other
# way to enable extended thinking, so the rule must know the model. A date-stamped id such as
# ``claude-sonnet-4-20250514`` has no minor version (the date is not one).
_CLAUDE_VERSION = re.compile(r"claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2}))?(?!\d)")
_BUDGET_TOKENS_DEPRECATED_FROM = (4, 6)
# From Claude 4.5 the model follows the system prompt closely; before that, emphasis is how you got tools used.
_RESPONSIVE_TO_EMPHASIS_FROM = (4, 5)

# An instruction to retry or continue with no stated bound (lintlang calls this H2). A sentence that also names
# a bound ("at most 3 times", "timeout") is fine.
_UNBOUNDED_RETRY_PHRASES = (
    "keep trying",
    "keep retrying",
    "retry until",
    "repeat until",
    "loop until",
    "continue until",
    "don't stop until",
    "do not stop until",
    "never give up",
    "until it works",
    "until it succeeds",
)
_RETRY_BOUND = re.compile(
    r"\b(?:at most|up to|no more than|maximum|max|timeout|limit|\d+\s+(?:times|attempts|retries|tries))\b"
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

# Subagents are picked by description alone, so near-identical descriptions make the choice a coin flip.
_WORD = re.compile(r"[a-z0-9]+")
_CONFUSABLE_JACCARD = 0.8
_MIN_DESCRIPTION_WORDS = 4


def rule_duplicate_tool_names(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    del ctx
    tools = resource.tools or []
    if len(tools) < 2:
        return []
    if len(tools) == len(set(tools)):
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="duplicate_tool_names",
            severity="warning",
            message="tools: lists the same tool name more than once.",
            tip="Remove duplicate tool entries to save context and avoid confusing the model.",
        )
    ]


def rule_high_temperature_with_tools(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    del ctx
    tools = resource.tools or []
    if not tools:
        return []
    if resource.temperature is None:
        return []
    if float(resource.temperature) < _HIGH_TEMP_WITH_TOOLS:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="high_temperature_with_tools",
            severity="warning",
            message=f"Temperature is {resource.temperature} with tools enabled (>= {_HIGH_TEMP_WITH_TOOLS}).",
            tip=(
                "Lower temperature (e.g. 0.2) for tool-heavy agents to reduce erratic tool selection. "
                "Reasoning models often fix sampling and expose `model_kwargs.reasoning_effort` instead."
            ),
        )
    ]


def _authored_prompt(resource: AgentResource) -> str:
    """The prompt as the author wrote it; rendered ``context.*()`` content is not their wording."""
    return resource.raw_system_prompt or resource.system_prompt or ""


def rule_aggressive_prompt_language(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Flag emphatic prompt language on Claude models that follow the prompt closely enough to over-trigger."""
    del ctx
    if not _claude_at_least(_agent_model_id(resource), _RESPONSIVE_TO_EMPHASIS_FROM):
        return []
    text = _authored_prompt(resource)
    emphatic = len(_EMPHATIC_WORDS.findall(text))
    low = text.lower()
    overtrigger = [p for p in _OVERTRIGGER_PHRASES if p in low]
    if emphatic < _EMPHATIC_WORDS_THRESHOLD and not overtrigger:
        return []
    reasons = []
    if emphatic >= _EMPHATIC_WORDS_THRESHOLD:
        reasons.append(f"{emphatic} shouted directives (MUST/NEVER/ALWAYS/CRITICAL…)")
    if overtrigger:
        reasons.append(f"“{overtrigger[0]} …” phrasing")
    return [
        DoctorFinding(
            agent=resource.name,
            rule="aggressive_prompt_language",
            severity="info",
            message=f"Prompt uses emphatic language ({'; '.join(reasons)}) that can make current models over-trigger.",
            tip="State the rule once in plain words and explain why; reserve emphasis for the one rule that must not break.",
        )
    ]


def _agent_model_id(resource: AgentResource) -> str | None:
    """The model the agent runs on: its own ``model_id``, else the active profile's; ``None`` if unresolvable."""
    if resource.model_id:
        return resource.model_id
    try:
        from abt.runtime_context import get_profile

        return get_profile().model_id or None
    except Exception:
        return None


def _claude_at_least(model_id: str | None, version: tuple[int, int]) -> bool:
    match = _CLAUDE_VERSION.search(model_id or "")
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2) or 0)) >= version


def rule_thinking_budget_tokens_deprecated(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn on ``thinking.budget_tokens`` when the agent's Claude model is 4.6 or newer."""
    from abt.runtime.agent_build.agent_config import _resolve_model_kwargs

    node = resource_to_node(resource, ctx.project_root)
    kwargs = _resolve_model_kwargs(node, ctx.manifest.project_config.for_agent(resource.name)) or {}
    thinking = kwargs.get("thinking")
    if not isinstance(thinking, dict) or thinking.get("budget_tokens") is None:
        return []
    model_id = _agent_model_id(resource)
    if not _claude_at_least(model_id, _BUDGET_TOKENS_DEPRECATED_FROM):
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="thinking_budget_tokens_deprecated",
            severity="warning",
            message=(
                f"model_kwargs.thinking.budget_tokens is deprecated on Claude 4.6 and rejected (HTTP 400) on "
                f"4.7 and later; this agent runs {model_id}."
            ),
            tip="Use adaptive thinking (`thinking: {type: adaptive}`) and set depth with `reasoning_effort`.",
        )
    ]


def rule_unbounded_retry_language(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Flag "keep trying until …" instructions that state no bound, for agents that can actually loop."""
    del ctx
    if not (resource.tools or resource.activates):
        return []
    unbounded = [
        sentence.strip()
        for sentence in _SENTENCE_SPLIT.split(_authored_prompt(resource))
        if any(p in sentence.lower() for p in _UNBOUNDED_RETRY_PHRASES) and not _RETRY_BOUND.search(sentence.lower())
    ]
    if not unbounded:
        return []
    quote = unbounded[0] if len(unbounded[0]) <= 100 else unbounded[0][:100].rstrip() + "\u2026"
    return [
        DoctorFinding(
            agent=resource.name,
            rule="unbounded_retry_language",
            severity="info",
            message=f"Prompt tells the agent to retry or continue with no stated bound (\u201c{quote}\u201d).",
            tip="Say how many attempts are allowed and what to do when they run out, e.g. \u201cat most 3 attempts, then report the failure\u201d.",
        )
    ]


def rule_confusable_subagents(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when two subagents of this agent have near-identical descriptions (callers choose by description)."""
    words: dict[str, set[str]] = {}
    for ref in resource.activates:
        target = ctx.manifest.agents.get(ref.name)
        found = set(_WORD.findall((target.description if target else "").lower()))
        if len(found) >= _MIN_DESCRIPTION_WORDS:
            words[ref.name] = found
    names = sorted(words)
    findings: list[DoctorFinding] = []
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            overlap = len(words[first] & words[second]) / len(words[first] | words[second])
            if overlap < _CONFUSABLE_JACCARD:
                continue
            findings.append(
                DoctorFinding(
                    agent=resource.name,
                    rule="confusable_subagents",
                    severity="warning",
                    message=f"Subagents {first!r} and {second!r} have near-identical descriptions ({overlap:.0%} word overlap).",
                    tip="The model picks between subagents by description: say what makes each one different, or merge them.",
                )
            )
    return findings


def _agent_on_depends_cycle(resource: AgentResource, ctx: DoctorRuleContext) -> bool:
    agents = ctx.manifest.agents
    name = resource.name
    if name not in agents:
        return False
    path: list[str] = []
    in_path: set[str] = set()

    def dfs(u: str) -> bool:
        if u in in_path:
            idx = path.index(u)
            return name in path[idx:]
        if u not in agents:
            return False
        path.append(u)
        in_path.add(u)
        for d in agents[u].activates or []:
            v = d.name
            if v not in agents:
                continue
            if dfs(v):
                path.pop()
                in_path.remove(u)
                return True
        path.pop()
        in_path.remove(u)
        return False

    return dfs(name)


def rule_handler_refs_resolved(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    """Warn when an agent lifecycle handler references a class missing from the manifest.

    This catches manifest drift (e.g. a handler file was deleted or renamed after the
    last ``abt compile``). Handler kwargs themselves are already validated at compile
    time; this rule only checks that every use-site still resolves to a known class.
    """
    use_sites = tuple(resource.on_success or ()) + tuple(resource.on_failure or ())
    if not use_sites:
        return []
    known = set(ctx.manifest.handlers.keys())
    missing = sorted({ref.class_name for ref in use_sites if ref.class_name not in known})
    if not missing:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="handler_refs_resolved",
            severity="warning",
            message=(f"Agent references handler class(es) missing from the compiled manifest: {', '.join(missing)}."),
            tip=(
                "Re-run ``abt compile`` after editing files under paths.handlers/, "
                "or update the on_success/on_failure frontmatter list."
            ),
        )
    ]


def rule_circular_delegation(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    if not _agent_on_depends_cycle(resource, ctx):
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="circular_delegation",
            severity="warning",
            message="activates graph has a cycle involving this agent.",
            tip="Break the delegation cycle in agent frontmatter so the DAG stays acyclic.",
        )
    ]


def rule_blocked_package_write_specs(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    from abt.packages.catalog import load_project_package_catalogs
    from abt.packages.expander import build_package_expander

    catalogs = load_project_package_catalogs(ctx.project_root)
    specs = [s for s in (resource.tools or []) if "__" in s and s.split("__", 1)[0] in catalogs]
    if not specs:
        return []
    expander = build_package_expander(ctx.project_root, ctx.manifest.project_config.packages)
    expanded = expander.expand_specs(specs)
    if not expanded.blocked_write_specs:
        return []
    blocked = ", ".join(expanded.blocked_write_specs)
    return [
        DoctorFinding(
            agent=resource.name,
            rule="blocked_package_write_specs",
            severity="error",
            message=f"Write package tool spec(s) blocked by config.packages: {blocked}",
            tip="Enable allow_writes on the package or component in abt.yaml, or remove the write spec.",
        )
    ]


def rule_package_abt_core_incompatible(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    from abt.packages.catalog import load_project_package_catalogs
    from abt.packages.spec import check_requires_abt_core, installed_abt_core_version

    catalogs = load_project_package_catalogs(ctx.project_root)
    specs = [s for s in (resource.tools or []) if "__" in s and s.split("__", 1)[0] in catalogs]
    if not specs:
        return []
    installed = installed_abt_core_version()
    findings: list[DoctorFinding] = []
    for shorthand in {s.split("__", 1)[0] for s in specs}:
        catalog = catalogs[shorthand]
        try:
            check_requires_abt_core(catalog.requires_abt_core, label=catalog.package_id, installed_version=installed)
        except ValueError as exc:
            findings.append(
                DoctorFinding(
                    agent=resource.name,
                    rule="package_abt_core_incompatible",
                    severity="error",
                    message=str(exc),
                    tip="Run `abt deps --upgrade` for a compatible package revision, or align the installed abt-core version.",
                )
            )
    return findings


def rule_invalid_package_tool_specs(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    from abt.packages.catalog import load_project_package_catalogs
    from abt.packages.expander import build_package_expander

    catalogs = load_project_package_catalogs(ctx.project_root)
    specs = [s for s in (resource.tools or []) if "__" in s and s.split("__", 1)[0] in catalogs]
    if not specs:
        return []
    expanded = build_package_expander(ctx.project_root, ctx.manifest.project_config.packages).expand_specs(specs)
    if not expanded.invalid_specs:
        return []
    details = "; ".join(expanded.invalid_specs)
    return [
        DoctorFinding(
            agent=resource.name,
            rule="invalid_package_tool_specs",
            severity="error",
            message=f"Invalid package tool spec(s): {details}",
            tip="Use provider__tool_name for individual tools, provider__* for all enabled tools, or enable allow_writes for write tools.",
        )
    ]


def rule_package_mcp_duplication(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    from abt.packages.catalog import load_project_package_catalogs
    from abt.packages.expander import build_package_expander

    catalogs = load_project_package_catalogs(ctx.project_root)
    package_specs = [s for s in (resource.tools or []) if "__" in s and s.split("__", 1)[0] in catalogs]
    mcp_specs = [s for s in (resource.tools or []) if "__" in s and s.split("__", 1)[0] not in catalogs]
    if not package_specs or not mcp_specs:
        return []
    expander = build_package_expander(ctx.project_root, ctx.manifest.project_config.packages)
    pkg_tools = set(expander.expand_specs(package_specs).registry_tools)
    mcp_names = {s.split("__", 1)[1] for s in mcp_specs if "__" in s}
    overlap = sorted(pkg_tools & mcp_names)
    if not overlap:
        return []
    return [
        DoctorFinding(
            agent=resource.name,
            rule="package_mcp_duplication",
            severity="info",
            message=f"Package and MCP specs may duplicate capability for: {', '.join(overlap)}",
            tip="Prefer package tools (zero schema cost) and remove overlapping MCP entries.",
        )
    ]


def rule_package_missing_credentials(resource: AgentResource, ctx: DoctorRuleContext) -> list[DoctorFinding]:
    from abt.packages.catalog import load_project_package_catalogs
    from abt.packages.expander import build_package_expander

    _CREDENTIAL_HINTS = {
        "databricks": "credentials.databricks in profiles.yaml",
        "atlassian": "credentials.atlassian in profiles.yaml",
        "slack": "credentials.slack in profiles.yaml",
        "git": "credentials.git in profiles.yaml",
        "gh": "GitHub CLI (gh) on PATH and GH_TOKEN/GITHUB_TOKEN for authenticated operations",
    }
    catalogs = load_project_package_catalogs(ctx.project_root)
    specs = [s for s in (resource.tools or []) if "__" in s and s.split("__", 1)[0] in catalogs]
    if not specs:
        return []
    expander = build_package_expander(ctx.project_root, ctx.manifest.project_config.packages)
    if not expander.expand_specs(specs).registry_tools:
        return []
    findings: list[DoctorFinding] = []
    try:
        from abt.runtime_context import get_profile

        profile = get_profile()
    except Exception:
        profile = None
    for shorthand in {s.split("__", 1)[0] for s in specs}:
        cred_key = shorthand
        if profile is not None and profile.get_credentials(cred_key):
            continue
        hint = _CREDENTIAL_HINTS.get(shorthand, f"credentials.{shorthand} in profiles.yaml")
        findings.append(
            DoctorFinding(
                agent=resource.name,
                rule="package_missing_credentials",
                severity="warning",
                message=f"Package {shorthand!r} tools configured but credentials may be missing.",
                tip=f"Configure {hint} before running this agent.",
            )
        )
    return findings


__all__ = [
    "rule_aggressive_prompt_language",
    "rule_blocked_package_write_specs",
    "rule_circular_delegation",
    "rule_confusable_subagents",
    "rule_duplicate_tool_names",
    "rule_handler_refs_resolved",
    "rule_high_temperature_with_tools",
    "rule_invalid_package_tool_specs",
    "rule_package_mcp_duplication",
    "rule_package_missing_credentials",
    "rule_thinking_budget_tokens_deprecated",
    "rule_unbounded_retry_language",
]
