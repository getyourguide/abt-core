"""LLM-powered prompt transforms before retriever ``retrieve()`` (RAG-style query shaping)."""

from __future__ import annotations

import re
from typing import Any, Protocol, runtime_checkable

from abt.infra.debug_log import preview_text_for_log
from abt.infra.stream_adapter import extract_text
from abt.log import get_logger

logger = get_logger(__name__)


def _pt_log_value(val: Any, *, str_max: int = 400, list_item_max: int = 220) -> Any:
    """Normalize values for DEBUG output (truncate strings / lists of strings)."""
    if isinstance(val, str):
        return preview_text_for_log(val, max_len=str_max)
    if isinstance(val, list) and val and isinstance(val[0], str):
        return [preview_text_for_log(x, max_len=list_item_max) for x in val]
    return val


def log_prompt_transform(event: str, *, strategy: str | None = None, **fields: Any) -> None:
    """Single DEBUG entry point for prompt-transform visibility (use with ``abt --debug``).

    All builtin strategies and :func:`apply_prompt_transforms` log through here so downstream
    users can filter on ``[PROMPT_TRANSFORM]`` and optional ``strategy=``.
    """
    parts: list[str] = [f"[PROMPT_TRANSFORM] {event}"]
    if strategy is not None:
        parts.append(f"strategy={strategy!r}")
    for key, raw in fields.items():
        parts.append(f"{key}={_pt_log_value(raw)!r}")
    logger.debug(" ".join(parts))


# ---------------------------------------------------------------------------
# Default instruction templates (single HumanMessage; no separate system required)
# ---------------------------------------------------------------------------

_REWRITE_DEFAULT_PROMPT = (
    "Given the following user message, extract the core search intent and "
    "rewrite it as a concise, effective search query. Remove conversational "
    "filler, greetings, and unnecessary details. Focus on the key concepts "
    "and entities.\n\n"
    "Return ONLY the rewritten search query, nothing else.\n\n"
    "User message: {query}"
)

_MULTI_QUERY_DEFAULT_PROMPT = (
    "Generate {num_variants} different search queries for the given message. "
    "Each query should approach the topic from a different angle, use different "
    "keywords, or emphasize a different aspect, while preserving the original "
    "intent.\n\n"
    "Return one query per line, nothing else.\n\n"
    "Original message: {query}"
)

_HYDE_DEFAULT_PROMPT = (
    "Write a short passage (2-3 sentences) that would appear in a document "
    "answering the following question. Do not answer the question directly -- "
    "write as if quoting from an authoritative reference document on the topic.\n\n"
    "Return ONLY the passage, nothing else.\n\n"
    "Question: {query}"
)

_STEP_BACK_DEFAULT_PROMPT = (
    "Given the following specific question, generate a single broader question "
    "that captures the underlying topic. Remove specific identifiers, dates, "
    "error codes, and narrow details. The broader question should help retrieve "
    "general reference material on the topic.\n\n"
    "Return ONLY the broader question, nothing else.\n\n"
    "Specific question: {query}"
)

_NUM_PREFIX_RE = re.compile(r"^\s*\d+[\.\)]\s*")


@runtime_checkable
class PromptTransformStrategy(Protocol):
    """Transform one or more search strings into one or more strings for retrieval."""

    name: str

    def transform(
        self,
        queries: list[str],
        *,
        config: dict[str, Any],
        model: Any,
    ) -> list[str]:
        """Return the next list of queries (may be longer than input for ``multi_query``)."""
        ...


def _invoke_text(model: Any, user_content: str) -> str:
    from langchain_core.messages import HumanMessage

    response = model.invoke([HumanMessage(content=user_content)])
    return extract_text(getattr(response, "content", response), sep="\n").strip()


def _template_for(strategy_name: str, config: dict[str, Any], default: str) -> str:
    """Resolve the instruction template for *strategy_name*.

    Resolution order (first non-blank wins):

    1. ``prompt_transform_config.prompts.<strategy_name>`` — per-step override.
    2. *default* — the strategy's built-in instruction.
    """
    per_step = (config.get("prompts") or {}).get(strategy_name)
    if per_step is not None and str(per_step).strip():
        return str(per_step).strip()
    return default


def _render_template(strategy: str, tmpl: str, **kwargs: Any) -> str:
    """Format *tmpl* with *kwargs*; raise a clear error if a placeholder is missing."""
    try:
        return tmpl.format(**kwargs)
    except KeyError as exc:
        missing = exc.args[0]
        available = ", ".join(f"{{{k}}}" for k in kwargs)
        raise ValueError(
            f"prompt_transform '{strategy}': instruction template is missing placeholder "
            f"{{{missing}}}. Available placeholders: {available}. "
            "Check your prompts.<strategy> override in prompt_transform_config."
        ) from exc


def _map_queries_with_llm(
    strategy: str,
    queries: list[str],
    *,
    tmpl: str,
    model: Any,
) -> list[str]:
    """Run template+LLM for each query; log each in/out pair at DEBUG."""
    out: list[str] = []
    for idx, q in enumerate(queries):
        user = _render_template(strategy, tmpl, query=q)
        text = _invoke_text(model, user)
        chosen = text if text.strip() else q
        log_prompt_transform(
            "io",
            strategy=strategy,
            idx=idx,
            in_preview=q,
            out_preview=chosen,
            llm_empty=not bool(text.strip()),
        )
        out.append(chosen)
    return out


def _strip_numbered_line(line: str) -> str:
    s = line.strip()
    while True:
        n = _NUM_PREFIX_RE.sub("", s, count=1)
        if n == s:
            break
        s = n.strip()
    return s


def parse_multi_query_lines(text: str, *, max_lines: int) -> list[str]:
    """Split model output into non-empty query lines (strips numbering)."""
    out: list[str] = []
    for line in (text or "").splitlines():
        cleaned = _strip_numbered_line(line)
        if cleaned:
            out.append(cleaned)
        if len(out) >= max_lines:
            break
    return out


def validate_prompt_transform_chain(names: list[str]) -> None:
    """Raise ``ValueError`` if the chain violates compile-time rules."""
    if len(names) > 2:
        raise ValueError(
            "prompt_transform chain has more than 2 steps (max 2). "
            "Combine logic into a custom transform or split retrievers."
        )
    if len(names) != len(set(names)):
        dup = next(n for n in names if names.count(n) > 1)
        raise ValueError(f"prompt_transform chain contains duplicate strategy {dup!r}.")
    if "multi_query" in names and names[-1] != "multi_query":
        suggested = [n for n in names if n != "multi_query"] + ["multi_query"]
        raise ValueError(
            "multi_query must be the last step in a prompt_transform chain; "
            "it fans out into multiple queries and later steps would run once per variant. "
            f"Use {suggested} instead of {list(names)}."
        )


class LLMRewriteTransform:
    name = "llm_rewrite"

    def transform(
        self,
        queries: list[str],
        *,
        config: dict[str, Any],
        model: Any,
    ) -> list[str]:
        tmpl = _template_for(self.name, config, _REWRITE_DEFAULT_PROMPT)
        return _map_queries_with_llm(self.name, queries, tmpl=tmpl, model=model)


class StepBackTransform:
    name = "step_back"

    def transform(
        self,
        queries: list[str],
        *,
        config: dict[str, Any],
        model: Any,
    ) -> list[str]:
        tmpl = _template_for(self.name, config, _STEP_BACK_DEFAULT_PROMPT)
        return _map_queries_with_llm(self.name, queries, tmpl=tmpl, model=model)


class HyDETransform:
    name = "hyde"

    def transform(
        self,
        queries: list[str],
        *,
        config: dict[str, Any],
        model: Any,
    ) -> list[str]:
        tmpl = _template_for(self.name, config, _HYDE_DEFAULT_PROMPT)
        return _map_queries_with_llm(self.name, queries, tmpl=tmpl, model=model)


class MultiQueryTransform:
    name = "multi_query"

    def transform(
        self,
        queries: list[str],
        *,
        config: dict[str, Any],
        model: Any,
    ) -> list[str]:
        num = int(config.get("num_variants", 3))
        if num < 1:
            num = 1
        include_original = bool(config.get("include_original", True))
        tmpl = _template_for(self.name, config, _MULTI_QUERY_DEFAULT_PROMPT)
        flat: list[str] = []
        seen: set[str] = set()
        for q in queries:
            user = _render_template(self.name, tmpl, query=q, num_variants=num)
            text = _invoke_text(model, user)
            log_prompt_transform(
                "io",
                strategy=self.name,
                in_preview=q,
                out_preview=text,
                llm_empty=not bool(text.strip()),
            )
            variants = parse_multi_query_lines(text, max_lines=num)
            log_prompt_transform(
                "parse",
                strategy=self.name,
                num_variants=num,
                include_original=include_original,
                parsed_line_count=len(variants),
                raw_llm=text,
                variants=variants,
            )
            if not variants:
                variants = [q]
            if include_original and q.strip():
                chunk = [q, *variants]
            else:
                chunk = list(variants)
            for item in chunk:
                s = item.strip()
                if s and s not in seen:
                    seen.add(s)
                    flat.append(s)
        log_prompt_transform(
            "deduped",
            strategy=self.name,
            output_count=len(flat),
            outputs=flat,
        )
        return flat if flat else queries


_BUILTIN_STRATEGIES: dict[str, PromptTransformStrategy] = {
    "llm_rewrite": LLMRewriteTransform(),
    "multi_query": MultiQueryTransform(),
    "hyde": HyDETransform(),
    "step_back": StepBackTransform(),
}


def resolve_prompt_transform(name: str) -> PromptTransformStrategy | None:
    return _BUILTIN_STRATEGIES.get(name)


def apply_prompt_transforms(
    transforms: list[str],
    query: str,
    *,
    config: dict[str, Any],
    model: Any,
) -> list[str]:
    """Apply a chain of transforms. Empty *transforms* returns ``[query]`` unchanged."""
    if not transforms:
        return [query]
    chain = " -> ".join(transforms)
    log_prompt_transform("chain_start", chain=chain, initial=query)
    queries = [query]
    for name in transforms:
        strategy = resolve_prompt_transform(name)
        if strategy is None:
            raise ValueError(f"Unknown prompt_transform strategy: {name!r}")
        before = list(queries)
        queries = strategy.transform(queries, config=config, model=model)
        log_prompt_transform(
            "step",
            strategy=name,
            in_count=len(before),
            out_count=len(queries),
            queries_in=before,
            queries_out=queries,
        )
    log_prompt_transform(
        "chain_done",
        chain=chain,
        final_count=len(queries),
        queries_out=queries,
    )
    return queries
