"""The on-node-success choke point — fires a node's own ``transformers:`` refs.

``on_node_success`` is called once per node execution that completed with ``ok=True`` — never
retrospectively at the end of a whole run (see module docstring on
:class:`abt.contracts.sinks.NodeSuccessSink` for why: a finalizer-only implementation would
silently drop an earlier node's transform whenever a *later* node in the same run fails).

Exposure dispatch is not agent-grain — it happens through explicit exposure sink nodes
in a workflow's own edge graph (:func:`abt.commands.dispatch_run.compose_phase.build_exposure_node_dispatcher`,
executed by :mod:`abt.core.orchestrator.workflow_executor`). This module only fires a
node's own ``transformers:`` against its own output, deduped on the stable ``RunResult.run_id``
(never ``id(result)``, since :class:`~abt.contracts.types.RunResult` is routinely rebuilt via
``dataclasses.replace()``).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from abt.contracts.types import RunResult
from abt.log import get_logger
from abt.profiles.models import ProfileTarget
from abt.transformers.registry import TransformBlockedError, TransformSkippedError

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource, WritableManifest
    from abt.transformers.discovery import TransformerResource

logger = get_logger(__name__)


class _TransformerAdapter:
    """Presents a standalone :class:`TransformerResource` the way ``run_transformers`` expects.

    The standalone resource stores an unresolved ``prompt_ref``; ``run_transformers``
    reads a pre-compiled ``prompt_template`` attribute. Resolving it lazily here — instead of
    adding a parallel wire-time compile step for standalone transformers — keeps the
    compile workflow untouched; cheap since ``manifest.prompts`` already holds compiled content.
    An inline ``system_prompt`` (mutually exclusive with ``prompt_ref``, enforced at discovery)
    is used as-is, with no ``prompts/`` lookup.
    """

    __slots__ = ("config", "credentials_ns", "model_id", "prompt_template", "temperature", "type")

    def __init__(self, resource: TransformerResource, *, manifest: WritableManifest) -> None:
        self.type = resource.type
        self.credentials_ns = resource.credentials_ns
        self.config = resource.config
        self.model_id = resource.model_id
        self.temperature = resource.temperature
        self.prompt_template: str | None = None
        if resource.system_prompt:
            self.prompt_template = resource.system_prompt.strip() or None
        elif resource.prompt_ref:
            prompt = manifest.prompts.get(resource.prompt_ref)
            if prompt is not None:
                self.prompt_template = (prompt.compiled_content or prompt.content or "").strip() or None


def _resolve_agent_transformers(agent: AgentResource, *, manifest: WritableManifest) -> dict[str, _TransformerAdapter]:
    out: dict[str, _TransformerAdapter] = {}
    for ref in agent.transformers:
        resource = manifest.transformers.get(ref.ref)
        if resource is None:
            # Dangling refs are rejected at compile time (E_UNKNOWN_RESOURCE_REF);
            # this is defense-in-depth against a stale/hand-edited manifest, not a real path.
            logger.warning("Agent %r: transformer ref %r not found in manifest; skipping", agent.name, ref.ref)
            continue
        out[ref.ref] = _TransformerAdapter(resource, manifest=manifest)
    return out


async def _run_agent_transformers(
    agent: AgentResource,
    rr: RunResult,
    *,
    manifest: WritableManifest,
    profile: ProfileTarget,
    project_root: Path,
    providers_dir: Path | None,
) -> RunResult:
    """Returns *rr*, transformed by *agent*'s own ``transformers:`` refs (unchanged if it declares none).

    A skip sets ``exposures_withheld``; a block or any other error fails the result. Either way the
    text is left as-is."""
    if not agent.transformers:
        return rr
    from abt.core.compose import arun_transformers

    try:
        transformers = _resolve_agent_transformers(agent, manifest=manifest)
        if not transformers:
            return rr
        new_text = await arun_transformers(
            transformers,
            text=rr.text,
            profile=profile,
            project_root=project_root,
            providers_dir=providers_dir,
            dry_run=False,
        )
        return replace(rr, text=new_text)
    except TransformSkippedError as exc:
        logger.info("Agent %r: transformer skipped: %s", agent.name, exc.reason)
        # A falsy reason would read as "not withheld" and fail open.
        return replace(rr, exposures_withheld=exc.reason or "transformer skipped")
    except TransformBlockedError as exc:
        logger.warning("Agent %r: transformer blocked output: %s", agent.name, exc.reason)
        return replace(rr, ok=False, error=exc.reason)
    except Exception as exc:
        # Fail closed: a broken gate/extractor must never let the untransformed output reach an exposure.
        logger.exception("Agent %r: transformer chain failed", agent.name)
        return replace(rr, ok=False, error=f"transformer error: {exc}")


def _already_fired(rr: RunResult, seen: set[str]) -> bool:
    """Dedup on ``rr.run_id`` — a second call for an already-seen ``run_id`` (the
    same execution reached twice, e.g. a diamond fan-in) is a no-op; two *different* executions
    of the same agent (distinct ``run_id``s, e.g. a fan-out) each fire independently."""
    if not rr.run_id:
        return False
    if rr.run_id in seen:
        return True
    seen.add(rr.run_id)
    return False


async def on_node_success(
    rr: RunResult,
    *,
    manifest: WritableManifest,
    seen: set[str],
    profile: ProfileTarget,
    project_root: Path,
    providers_dir: Path | None = None,
    transform_capture: dict[str, str] | None = None,
) -> RunResult | None:
    """Fire *rr*'s own transformers — the on-node-success choke point for agent-grain
    post-processing. Exposure dispatch is not agent-grain; it happens through explicit
    exposure sink nodes in a workflow's own edge graph (see
    :mod:`abt.core.orchestrator.workflow_executor`).

    Returns the post-transformer ``RunResult`` when a transformer modified the text, withheld
    the exposures or failed the result, or ``None`` when nothing changed (no agent, no transformers, dedup hit, or
    the transformer left the text unchanged).

    ``transform_capture``, if given, is keyed by ``rr.run_id`` and records the transformed
    text so the CLI's dispatch entry-node print (:mod:`abt.commands.dispatch_run.workflow_phase`)
    can show it without re-running the transformer.
    See :func:`_already_fired` for the run_id dedup rule.
    """
    if not rr.ok or _already_fired(rr, seen):
        return None

    agent = manifest.agents.get(rr.agent_name)
    if agent is None or not agent.transformers:
        return None

    transformed = await _run_agent_transformers(
        agent,
        rr,
        manifest=manifest,
        profile=profile,
        project_root=project_root,
        providers_dir=providers_dir,
    )
    text_changed = transformed.text != rr.text
    if text_changed and transform_capture is not None and rr.run_id:
        transform_capture[rr.run_id] = transformed.text
    return transformed if text_changed or transformed.exposures_withheld or not transformed.ok else None


__all__ = ["on_node_success"]
