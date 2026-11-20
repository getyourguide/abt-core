"""Where each Jinja template of a project lives, for errors that must name a file."""

from __future__ import annotations

from pathlib import Path

from abt.artifacts.compile_workflow.types import DiscoveryPhaseResult
from abt.context import extract_required_var_names
from abt.context.jinja_refs import INVALID_JINJA_PREFIX, is_jinja_syntax_error, jinja_syntax_error


def template_texts(discovery: DiscoveryPhaseResult, root: Path) -> list[tuple[str, str]]:
    """``(project-relative file, template text)`` for every template compile scans for ``var()`` and ``context``."""
    texts: list[tuple[str, str]] = []
    for node in discovery.nodes.values():
        origin = node.source_path.absolute()
        rel = origin.relative_to(root).as_posix() if origin.is_relative_to(root) else str(origin)
        texts.append((rel, node.raw_system_prompt or node.system_prompt or ""))
        texts.extend((rel, t) for t in node.raw_var_templates.values() if isinstance(t, str))
    texts.extend((pr.source_path, pr.content) for pr in discovery.prompt_resources.values())
    texts.extend((f"context/{name}.md", body) for name, body in discovery.local_context_raw.items())
    io_resources = (
        *discovery.source_resources.values(),
        *discovery.exposure_resources.values(),
        *discovery.retriever_resources.values(),
        *discovery.transformer_resources.values(),
    )
    for res in io_resources:
        values = [
            *res.config.values(),
            getattr(res, "query", None),
            *getattr(res, "prompt_transform_config", {}).values(),
        ]
        texts.extend((res.source_path, v) for v in values if isinstance(v, str))
    return [(origin, text) for origin, text in texts if text.strip()]


def files_using_vars(names: list[str], texts: list[tuple[str, str]]) -> dict[str, list[str]]:
    """The files in *texts* that use each required ``var()`` name, in discovery order."""
    found: dict[str, list[str]] = {n: [] for n in names}
    for origin, text in texts:
        used = extract_required_var_names(text)
        for name in names:
            if name in used and origin not in found[name]:
                found[name].append(origin)
    return found


def raise_located_template_error(exc: Exception, discovery: DiscoveryPhaseResult | None, root: Path) -> None:
    """Raise *exc* again as a :class:`ValueError` naming the file, when it is a Jinja syntax error that can be placed.

    The parsers that raise it only see text, so the file is found afterwards by parsing each template again. Any
    other error, or one in no file, returns and leaves the caller to re-raise the original.
    """
    if discovery is None or not is_jinja_syntax_error(exc):
        return
    broken = [
        (origin, reason)
        for origin, text in template_texts(discovery, root)
        if (reason := jinja_syntax_error(text)) is not None
    ]
    if not broken:
        return
    # A selective compile can leave an unrelated broken file earlier in the order, so prefer the one whose message matches.
    origin, reason = next(((o, r) for o, r in broken if r in str(exc)), broken[0])
    raise ValueError(f"{origin}: {INVALID_JINJA_PREFIX}: {reason}") from exc
