"""Optional LLM-powered doctor rules (``--deep``)."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

import orjson

from abt.doctor.models import JUDGE_SAME_MODEL_RULE, PROJECT_SCOPE, PROMPT_REVIEW_RULE, DoctorFinding
from abt.infra.concurrency import cap_by_threads_budget
from abt.infra.stream_adapter import extract_text
from abt.llm_providers import create_model
from abt.log import get_logger
from abt.runtime_context import get_profile

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource
    from abt.project import ProjectConfig

logger = get_logger(__name__)

_DOCTOR_DEEP_SYSTEM = """You are a senior prompt engineer reviewing ONE aspect of an AI agent definition.

Aspect under review: {dimension}
Question: {question}

The definition lists **Subagents** and an **Output schema**. The framework wires both, not the prompt:
subagents are called through a built-in `task` tool, and the output schema is enforced on the final
response. Do not report a missing delegation mechanism or schema definition when those are listed.

Respond with ONLY a JSON object (no markdown fences) with keys:
- "verdict": "pass", "fail" or "unknown"
- "evidence": a short quote from the prompt that supports a "fail" (empty otherwise)
- "message": one concise, actionable sentence (empty on "pass" or "unknown")

Use "unknown" when the definition does not give you enough to judge; do not guess."""

# Anthropic: grade each dimension with a separate, isolated judge call so one verdict cannot colour another.
_DEEP_DIMENSIONS: tuple[tuple[str, str], ...] = (
    (
        "exit_conditions",
        "Does the prompt give the agent a clear way to know it is done, or could its instructions cause "
        "it to loop or never finish?",
    ),
    (
        "tool_routing",
        "Is it clear which tool (or subagent) to use when, with no overlapping or unexplained choices?",
    ),
    (
        "contradictions",
        "Do two instructions contradict each other? Fail only if you can quote both of them.",
    ),
    (
        "altitude",
        "Does the prompt force exact behavior with brittle if-else logic or a long list of edge-case rules? "
        "A short, goal-oriented prompt passes: brevity is not a defect. Fail only if you can quote the brittle rules.",
    ),
)

# An agent with no tools and no subagents answers once: it has nothing to route and cannot loop, so judging these
# dimensions anyway only produces "no exit condition" / "has no tools" nags on a plain text-reply agent.
_NEEDS_TOOLS_OR_SUBAGENTS = frozenset({"exit_conditions", "tool_routing"})
_MAX_EVIDENCE_CHARS = 160

_USER_TEMPLATE = """## Agent name
{name}

## Tools (names only)
{tools}

## Subagents (called through the framework's `task` tool)
{subagents}

## Output schema (enforced on the final response by the framework)
{output_schema}

## System prompt
{prompt}
"""


_JSON_OBJECT = re.compile(r"\{[\s\S]*\}")


def _truncate(text: str, max_chars: int) -> str:
    t = (text or "").strip()
    if len(t) <= max_chars:
        return t
    return t[:max_chars] + "\n\n[... truncated for review ...]"


def _output_schema_label(resource: AgentResource) -> str:
    schema = resource.output_schema
    if not schema:
        return "(none)"
    if isinstance(schema, dict):
        return f"inline JSON Schema {schema.get('title', '')}".strip()
    return schema


def _parse_verdict(raw: str) -> str | None:
    """Return the finding message for a ``fail`` verdict; ``None`` for pass, unknown or unparseable."""
    text = (raw or "").strip()
    m = _JSON_OBJECT.search(text)
    if not m:
        return None
    try:
        data = orjson.loads(m.group(0))
    except orjson.JSONDecodeError:
        logger.warning("doctor deep: invalid JSON from judge: %s", text[:200])
        return None
    if not isinstance(data, dict) or str(data.get("verdict", "")).lower() != "fail":
        return None
    msg = str(data.get("message", "")).strip()
    if not msg:
        return None
    evidence = str(data.get("evidence", "")).strip()
    if len(evidence) > _MAX_EVIDENCE_CHARS:
        evidence = evidence[:_MAX_EVIDENCE_CHARS].rstrip() + "\u2026"
    return f"{msg} (\u201c{evidence}\u201d)" if evidence else msg


async def llm_prompt_review(
    resource: AgentResource,
    *,
    project_config: ProjectConfig | None,
    max_prompt_chars: int = 14_000,
) -> list[DoctorFinding]:
    """Judge the agent definition one rubric dimension at a time; only ``fail`` verdicts become findings."""
    from langchain_core.messages import HumanMessage, SystemMessage

    profile = get_profile()
    model_id = project_config.judge_model_id if project_config is not None else None
    temperature = project_config.judge_temperature if project_config is not None else None
    _extra = {"temperature": temperature} if temperature is not None else None
    model = create_model(profile, model_id=model_id, extra_model_kwargs=_extra)
    tools_line = ", ".join(resource.tools) if resource.tools else "(none)"
    user_content = _USER_TEMPLATE.format(
        name=resource.name,
        tools=tools_line,
        subagents=", ".join(d.name for d in resource.activates) or "(none)",
        output_schema=_output_schema_label(resource),
        prompt=_truncate(resource.system_prompt or "", max_prompt_chars),
    )
    findings: list[DoctorFinding] = []
    judged = [
        (dimension, question)
        for dimension, question in _DEEP_DIMENSIONS
        if dimension not in _NEEDS_TOOLS_OR_SUBAGENTS or resource.tools or resource.activates
    ]
    for dimension, question in judged:
        messages = [
            SystemMessage(content=_DOCTOR_DEEP_SYSTEM.format(dimension=dimension, question=question)),
            HumanMessage(content=user_content),
        ]
        try:
            response = await model.ainvoke(messages)
        except Exception:
            logger.exception("doctor deep: LLM invocation failed for agent %s (%s)", resource.name, dimension)
            findings.append(
                DoctorFinding(
                    agent=resource.name,
                    rule=PROMPT_REVIEW_RULE,
                    severity="warning",
                    message="LLM prompt review failed (model invocation error).",
                    tip="Check profile credentials and judge_model_id in abt.yaml.",
                    from_llm=True,
                )
            )
            return findings
        msg = _parse_verdict(extract_text(response.content, sep="\n"))
        if msg is None:
            continue
        findings.append(
            DoctorFinding(
                agent=resource.name,
                rule=PROMPT_REVIEW_RULE,
                severity="warning",
                message=f"[{dimension}] {msg}",
                tip="Revise the system prompt to address this finding; re-run abt doctor --deep to verify.",
                from_llm=True,
            )
        )
    return findings


def _same_model_finding(agents: list[AgentResource], project_config: ProjectConfig | None) -> DoctorFinding | None:
    """Flag a judge pinned to the same model as the agents it grades (self-preference inflates scores).

    Only an explicit ``judge_model_id`` is compared: with none set the judge is the profile's default model,
    which is what every fresh project gets, and a finding nobody can have avoided is noise.
    """
    judge_id = (project_config.judge_model_id if project_config is not None else None) or None
    if judge_id is None:
        return None
    try:
        default_id = get_profile().model_id
    except Exception:
        default_id = None
    same = sorted(ar.name for ar in agents if (ar.model_id or default_id) == judge_id)
    if not same:
        return None
    shown = ", ".join(same[:3]) + ("\u2026" if len(same) > 3 else "")
    return DoctorFinding(
        agent=PROJECT_SCOPE,
        rule=JUDGE_SAME_MODEL_RULE,
        severity="info",
        message=f"The --deep judge is the same model as {len(same)} agent(s) it reviews ({shown}).",
        tip="Set config.testing.judge_model_id to a different model (ideally another family): judges favor their own style.",
        from_llm=True,
    )


#: Rule ids the ``--deep`` pass reports under; ``doctor.disable`` may name them.
DEEP_RULE_IDS: tuple[str, ...] = (PROMPT_REVIEW_RULE, JUDGE_SAME_MODEL_RULE)


async def collect_deep_findings(
    agents: list[AgentResource],
    *,
    project_config: ProjectConfig | None,
) -> tuple[DoctorFinding, ...]:
    """Run LLM review for each agent with bounded concurrency.

    ``config.doctor.deep_max_concurrency`` in ``abt.yaml`` caps how many reviews run at
    once (default 4) to limit burst traffic to the provider while shortening wall-clock time
    versus a fully sequential loop. The global ``--threads`` / ``ABT_THREADS`` budget further
    caps this value, so doctor never exceeds the user's declared concurrency cap.
    """
    if not agents:
        return ()
    raw = 4 if project_config is None else int(project_config.doctor_deep_max_concurrency)
    max_con = cap_by_threads_budget(raw)
    sem = asyncio.Semaphore(max_con)

    async def _one(ar: AgentResource) -> list[DoctorFinding]:
        async with sem:
            return await llm_prompt_review(ar, project_config=project_config)

    batches = await asyncio.gather(*[_one(ar) for ar in agents])
    all_f: list[DoctorFinding] = [f for batch in batches for f in batch]
    bias = _same_model_finding(agents, project_config)
    if bias is not None:
        all_f.insert(0, bias)
    return tuple(all_f)


__all__ = ["DEEP_RULE_IDS", "collect_deep_findings", "llm_prompt_review"]
