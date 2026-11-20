"""Runtime user-message composition (prompts + source substitution + retriever enrichment).

Source providers and retriever providers are synchronous, blocking I/O (HTTP, SDK clients,
``time.sleep`` retries). Async callers — every workflow node runs on the event loop — must go
through :func:`afetch_source_payload` / :func:`arun_retrievers_parallel` /
:func:`arun_transformers`, the one choke point
that moves that work onto a worker thread so concurrent nodes never serialize behind it.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.context import VarCallable
from abt.infra.debug_log import log_debug_event
from abt.infra.tool_call_artifacts import strip_leaked_tool_call_artifacts
from abt.llm_providers import create_model
from abt.log import get_logger
from abt.profiles.models import ProfileTarget
from abt.retrievers.prompt_transform import apply_prompt_transforms, log_prompt_transform
from abt.retrievers.registry import RetrieverProvider, resolve_retriever_provider
from abt.transformers.logging import log_workflow_transformer, preview_text_for_log
from abt.transformers.registry import TransformerProvider, resolve_transformer_provider

if TYPE_CHECKING:
    from abt.infra.llm.image_support import ImageAttachment
    from abt.sources import SourceResource

logger = get_logger(__name__)

# Matches ``{{ upstream('name') }}`` or ``{{ source('name') }}`` — both read a predecessor
# workflow node's output text, resolved from `upstream_outputs`. The two spellings are pure
# naming convention (`source()` for a fetched source node, `upstream()` for another agent's
# output) — same substitution, same dict, no kind enforcement (a name that isn't an actual
# predecessor, or when `upstream_outputs` is empty/None, is left as literal text either way).
_UPSTREAM_REF_PATTERN = r"\{\{\s*(?:upstream|source)\s*\(\s*(?P<quote>['\"])(?P<name>[^'\"]+)(?P=quote)\s*\)\s*\}\}"
_UPSTREAM_REF_RE = re.compile(_UPSTREAM_REF_PATTERN)

# One alternation over ``{{ task() }}``, ``{{ var('name'[, 'default' | default='default']) }}`` and the upstream
# form above, for a retriever's ``query_template`` — the only place these still need runtime regex expansion
# (prompt overrides render through abt.context.render_prompt_override()). One pattern means one pass: text a
# match is replaced with is never scanned for further matches.
_QUERY_REF_RE = re.compile(
    r"(?P<task>\{\{\s*task\s*\(\s*\)\s*\}\})"
    r"|\{\{\s*var\s*\(\s*(?P<vq>['\"])(?P<vname>[^'\"]+)(?P=vq)"
    r"(?:\s*,\s*(?:default\s*=\s*)?(?P<vdq>['\"])(?P<vdefault>[^'\"]*)(?P=vdq))?\s*\)\s*\}\}"
    # Group names renamed: one pattern cannot repeat ``quote``/``name``.
    "|"
    + _UPSTREAM_REF_PATTERN.replace("?P<quote>", "?P<uq>").replace("?P=quote", "?P=uq").replace("?P<name>", "?P<uname>")
)


def render_upstream_refs(text: str, upstream_outputs: dict[str, str] | None) -> str:
    """Expand ``{{ upstream('name') }}``/``{{ source('name') }}`` against *upstream_outputs*.

    A name that isn't an actual predecessor (or when *upstream_outputs* is empty/``None``) is
    left as literal text.
    """
    if not text or "{{" not in text:
        return text
    outputs = upstream_outputs or {}

    def _sub(m: re.Match[str]) -> str:
        return outputs.get(m.group("name"), m.group(0))

    return _UPSTREAM_REF_RE.sub(_sub, text)


def enrich_with_retrievers(composed_message: str, retriever_payloads: dict[str, str]) -> str:
    """Append ``<retrieved>`` blocks after the composed user message.

    Same strip as :func:`_wrap_source_block`, same reason.
    """
    if not retriever_payloads:
        return composed_message
    blocks = [
        f'<retrieved name="{name}">\n{strip_leaked_tool_call_artifacts(payload)}\n</retrieved>'
        for name, payload in sorted(retriever_payloads.items(), key=lambda kv: kv[0])
    ]
    return f"{composed_message}\n\n" + "\n\n".join(blocks)


async def afetch_source_payload(
    src: SourceResource,
    *,
    var_callable: VarCallable,
    profile: ProfileTarget,
    providers_dir: Path | None,
) -> tuple[str, list[ImageAttachment]]:
    """Fetch one source payload off the event loop; returns ``(text, images it pushed)``.

    The image buffer is activated inside the worker thread (it is a contextvar), so images a
    provider pushes during this fetch are collected for this call only.
    """
    from abt.infra.llm.image_support import activate_image_buffer, deactivate_image_buffer
    from abt.sources import fetch_source_payload

    def _fetch() -> tuple[str, list[ImageAttachment]]:
        buf = activate_image_buffer()
        try:
            text = fetch_source_payload(src, var_callable=var_callable, profile=profile, providers_dir=providers_dir)
        finally:
            deactivate_image_buffer()
        return text, buf

    return await asyncio.to_thread(_fetch)


async def arun_retrievers_parallel(retrievers: dict[str, Any], **kwargs: Any) -> dict[str, str]:
    """:func:`run_retrievers_parallel` off the event loop (same arguments)."""
    if not retrievers:
        return {}
    return await asyncio.to_thread(run_retrievers_parallel, retrievers, **kwargs)


def run_retrievers_parallel(
    retrievers: dict[str, Any],
    *,
    default_query: str,
    task_stub: str,
    var_callable: VarCallable,
    profile: ProfileTarget,
    project_root: Any,
    providers_dir: Any,
    dry_run: bool,
    upstream_outputs: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve each retriever query and call provider.retrieve (parallel when budget > 1)."""
    from abt.core.components.retriever_executor import run_named_jobs_parallel

    out: dict[str, str] = {}
    if not retrievers:
        return out
    jobs: dict[str, Callable[[], str]] = {}
    transform_models: dict[tuple[str | None, float | None], Any] = {}
    transform_lock = threading.Lock()
    for rname, rsrc in retrievers.items():
        if dry_run:
            pt = _coerce_prompt_transform_tuple(getattr(rsrc, "prompt_transform", None))
            transforms_str = " -> ".join(pt) if pt else "(none)"
            out[rname] = (
                f"# dry-run: retriever {rname!r} ({rsrc.type}) not executed\n# prompt_transform: {transforms_str}\n"
            )
            log_debug_event(
                "[RETRIEVER]",
                "dry_run",
                retriever=rname,
                type=str(getattr(rsrc, "type", "") or ""),
                prompt_transform=transforms_str,
            )
            continue
        jobs[rname] = lambda rname=rname, rsrc=rsrc: _execute_retriever(
            rname,
            rsrc,
            default_query=default_query,
            task_stub=task_stub,
            var_callable=var_callable,
            profile=profile,
            project_root=project_root,
            providers_dir=providers_dir,
            transform_models=transform_models,
            transform_lock=transform_lock,
            upstream_outputs=upstream_outputs,
        )
    if jobs:
        out.update(run_named_jobs_parallel(jobs))
    return out


def _execute_retriever(
    rname: str,
    rsrc: Any,
    *,
    default_query: str,
    task_stub: str,
    var_callable: VarCallable,
    profile: ProfileTarget,
    project_root: Any,
    providers_dir: Any,
    transform_models: dict[tuple[str | None, float | None], Any],
    transform_lock: threading.Lock,
    upstream_outputs: dict[str, str] | None = None,
) -> str:
    tmpl = (rsrc.query_template or "").strip()
    query = (
        default_query
        if not tmpl
        else _expand_retriever_query_template(
            tmpl,
            default_query=default_query,
            task_stub=task_stub,
            merged_vars=var_callable.as_str_dict(),
            upstream_outputs=upstream_outputs,
        )
    )
    pt_tuple = _coerce_prompt_transform_tuple(getattr(rsrc, "prompt_transform", None))
    ptc_raw = getattr(rsrc, "prompt_transform_config", None)
    ptc = dict(ptc_raw) if isinstance(ptc_raw, dict) else {}
    if pt_tuple:
        mid = ptc.get("model_id")
        mid_s = str(mid).strip() if mid is not None and str(mid).strip() else None
        raw_temp = ptc.get("temperature")
        if raw_temp is not None:
            try:
                temp = float(raw_temp)
            except (TypeError, ValueError):
                raise ValueError(
                    f"Retriever '{rname}': prompt_transform_config.temperature must be a number, got {raw_temp!r}."
                ) from None
        else:
            temp = profile.temperature
        tkey = (mid_s, temp)
        with transform_lock:
            if tkey not in transform_models:
                _extra = {"temperature": temp} if temp is not None else None
                transform_models[tkey] = create_model(profile, model_id=mid_s, extra_model_kwargs=_extra)
            model = transform_models[tkey]
        queries = apply_prompt_transforms(list(pt_tuple), query, config=ptc, model=model)
        log_prompt_transform(
            "retriever",
            retriever=rname,
            chain=" -> ".join(pt_tuple),
            base_query=query,
            retrieval_count=len(queries),
            retrieval_queries=queries,
        )
    else:
        queries = [query]
    log_debug_event(
        "[RETRIEVER]",
        "queries",
        retriever=rname,
        type=str(getattr(rsrc, "type", "") or ""),
        count=len(queries),
        queries=list(queries),
    )
    prov = resolve_retriever_provider(rsrc.type, providers_dir=providers_dir)
    if prov is None:
        raise ValueError(f"No retriever provider registered for type {rsrc.type!r}")
    creds_ns = (rsrc.credentials_ns or "").strip()
    creds = profile.get_credentials(creds_ns) if creds_ns else {}
    results: list[str] = []
    seen: set[str] = set()
    for qi, q in enumerate(queries):
        result = _call_retriever(prov, query=q, config=rsrc.config, project_root=project_root, credentials=creds)
        if result and result not in seen:
            results.append(result)
            seen.add(result)
            if len(queries) > 1:
                log_debug_event(
                    "[RETRIEVER]",
                    "partial",
                    retriever=rname,
                    query_index=qi,
                    query_preview=preview_text_for_log(q),
                    result_preview=preview_text_for_log(result),
                )
    merged = "\n\n".join(results)
    log_debug_event(
        "[RETRIEVER]",
        "result",
        retriever=rname,
        type=str(getattr(rsrc, "type", "") or ""),
        result_chars=len(merged),
        result_preview=preview_text_for_log(merged),
    )
    return merged


def _coerce_prompt_transform_tuple(raw: Any) -> tuple[str, ...]:
    """Normalize manifest ``prompt_transform``; ignore non-sequence test doubles."""
    if isinstance(raw, tuple) and raw:
        return tuple(str(x).strip() for x in raw if str(x).strip())
    if isinstance(raw, list) and raw:
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return ()


def _expand_retriever_query_template(
    tmpl: str,
    *,
    default_query: str,
    task_stub: str,
    merged_vars: dict[str, str],
    upstream_outputs: dict[str, str] | None = None,
) -> str:
    outputs = upstream_outputs or {}

    def _sub(m: re.Match[str]) -> str:
        if m.group("task") is not None:
            return task_stub
        if (name := m.group("vname")) is not None:
            if name in merged_vars:
                return merged_vars[name]
            default = m.group("vdefault")
            return default if default is not None else m.group(0)
        return outputs.get(m.group("uname"), m.group(0))

    body = _QUERY_REF_RE.sub(_sub, tmpl)
    return body if body.strip() else default_query


def _call_retriever(
    prov: RetrieverProvider,
    *,
    query: str,
    config: dict[str, Any],
    project_root: Any,
    credentials: dict[str, str],
) -> str:
    impl = prov() if inspect.isclass(prov) else prov
    result = impl.retrieve(
        query=query,
        config=config,
        project_root=project_root,
        credentials=credentials,
    )
    if result is None:
        logger.warning(
            "Retriever provider %r returned None instead of a string; treating as empty.",
            type(impl).__name__,
        )
    return str(result or "")


_LLM_TRANSFORMER_TYPES = frozenset({"llm_rewrite", "llm_guard"})


async def arun_transformers(transformers: dict[str, Any], **kwargs: Any) -> str:
    """:func:`run_transformers` off the event loop (same arguments)."""
    if not transformers:
        return str(kwargs.get("text") or "")
    return await asyncio.to_thread(run_transformers, transformers, **kwargs)


def run_transformers(
    transformers: dict[str, Any],
    *,
    text: str,
    profile: ProfileTarget,
    project_root: Any,
    providers_dir: Any,
    dry_run: bool,
) -> str:
    """Apply an agent's own transformers sequentially (post-agent)."""
    if not transformers:
        return text
    out = str(text or "")
    llm_models: dict[tuple[str | None, float | None], Any] = {}
    root = Path(project_root).absolute()
    for tname, tsrc in transformers.items():
        typ = getattr(tsrc, "type", "") or ""
        if dry_run:
            log_workflow_transformer(
                "dry_run",
                name=tname,
                transformer_type=typ,
                input_preview=preview_text_for_log(out),
            )
            out = f"{out}\n\n# dry-run: transformer {tname!r} ({typ}) not executed\n"
            continue
        cfg = dict(getattr(tsrc, "config", None) or {})
        if typ in _LLM_TRANSFORMER_TYPES:
            mid = getattr(tsrc, "model_id", None)
            mid_s = str(mid).strip() if mid is not None and str(mid).strip() else None
            raw_temp = getattr(tsrc, "temperature", None)
            if raw_temp is not None:
                try:
                    temp = float(raw_temp)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Transformer '{tname}': temperature must be a number, got {raw_temp!r}.") from exc
            else:
                temp = profile.temperature
            tkey = (mid_s, temp)
            if tkey not in llm_models:
                _extra = {"temperature": temp} if temp is not None else None
                llm_models[tkey] = create_model(profile, model_id=mid_s, extra_model_kwargs=_extra)
            cfg["_model"] = llm_models[tkey]
        tmpl = getattr(tsrc, "prompt_template", None)
        if typ == "llm_rewrite" and tmpl and str(tmpl).strip():
            cfg["_llm_rewrite_prompt"] = str(tmpl).strip()
        prov = resolve_transformer_provider(typ, providers_dir=providers_dir)
        if prov is None:
            raise ValueError(f"No transformer provider registered for type {typ!r}")
        creds_ns = (getattr(tsrc, "credentials_ns", "") or "").strip()
        creds = profile.get_credentials(creds_ns) if creds_ns else {}
        log_workflow_transformer(
            "begin",
            name=tname,
            transformer_type=typ,
            input_preview=preview_text_for_log(out),
        )
        out = _call_transformer(
            prov,
            text=out,
            config=cfg,
            project_root=root,
            credentials=creds,
        )
        log_workflow_transformer(
            "end",
            name=tname,
            transformer_type=typ,
            output_preview=preview_text_for_log(out),
        )
    return out


def _call_transformer(
    prov: TransformerProvider,
    *,
    text: str,
    config: dict[str, Any],
    project_root: Path,
    credentials: dict[str, str],
) -> str:
    impl = prov() if inspect.isclass(prov) else prov
    result = impl.transform(
        text=text,
        config=config,
        project_root=project_root,
        credentials=credentials,
    )
    if result is None:
        logger.warning(
            "Transformer provider %r returned None; preserving original text unchanged.",
            type(impl).__name__,
        )
        return text
    return str(result)
