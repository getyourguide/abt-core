"""Unit tests for ``abt.core.compose`` (prompt + source substitution + retriever helpers)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from abt.context import VarCallable
from abt.core.compose import enrich_with_retrievers, render_upstream_refs, run_retrievers_parallel
from abt.profiles.models import ProfileTarget

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


def test_render_prompt_override_renders_var() -> None:
    """Regression: a `-p`/dispatch-override prompt containing `var()`
    must resolve against the real vars, not reach the model as raw Jinja."""
    from abt.context import render_prompt_override

    rendered = render_prompt_override(
        "Page ID: {{ var('page_id') }}",
        var_callable=VarCallable({"page_id": "42"}),
    )
    assert rendered == "Page ID: 42"


def test_render_prompt_override_leaves_code_spans_untouched() -> None:
    """Addresses a Copilot review comment on the first version of this fix (a bare
    regex over the raw body): a literal ``{{ var(...) }}`` shown as a markdown code
    example must stay literal, matching compile-time prompt rendering, which masks
    code spans before templating. render_prompt_override goes through render_prompt(),
    which already does this masking — only the *real* var() call outside the span
    should render."""
    from abt.context import render_prompt_override

    rendered = render_prompt_override(
        "Use `{{ var('name') }}` as an example. Real value: {{ var('page_id') }}",
        var_callable=VarCallable({"page_id": "42"}),
    )
    assert rendered == "Use `{{ var('name') }}` as an example. Real value: 42"


def test_render_prompt_override_default_used_when_missing() -> None:
    from abt.context import render_prompt_override

    rendered = render_prompt_override(
        "Concept: {{ var('k8s_concept', 'CrashLoopBackOff') }}",
        var_callable=VarCallable({}),
    )
    assert rendered == "Concept: CrashLoopBackOff"


def test_render_prompt_override_supplied_wins_over_default() -> None:
    from abt.context import render_prompt_override

    rendered = render_prompt_override(
        "Concept: {{ var('k8s_concept', 'CrashLoopBackOff') }}",
        var_callable=VarCallable({"k8s_concept": "OOMKilled"}),
    )
    assert rendered == "Concept: OOMKilled"


def test_render_prompt_override_missing_required_raises() -> None:
    """Missing var with no default must fail loudly, not silently ship literal Jinja."""
    from jinja2.exceptions import UndefinedError

    from abt.context import render_prompt_override

    with pytest.raises(UndefinedError):
        render_prompt_override("{{ var('totally_undeclared') }}", var_callable=VarCallable({}))


def test_render_prompt_override_context_call_raises() -> None:
    """A ``-p`` override isn't tied to any agent's declared ``context:`` block, so
    ``context.foo()`` in override text has nothing to resolve against and must fail
    loudly (StrictUndefined), not silently ship the literal Jinja to the model."""
    from jinja2.exceptions import UndefinedError

    from abt.context import render_prompt_override

    with pytest.raises(UndefinedError):
        render_prompt_override("{{ context.foo('bar') }}", var_callable=VarCallable({}))


def test_render_prompt_override_freezes_source_and_upstream_to_literal_syntax() -> None:
    """``source()``/``upstream()`` in a ``-p`` override always freeze back to their own
    literal call syntax (see WorkflowRefPlaceholderCallable) — the real substitution
    happens later against a workflow's predecessor outputs, which an ad hoc CLI override
    has no access to."""
    from abt.context import render_prompt_override

    rendered = render_prompt_override(
        "Page {{ var('page_id') }}: {{ source('doc') }} / {{ upstream('agent_a') }}",
        var_callable=VarCallable({"page_id": "42"}),
    )
    assert rendered == "Page 42: {{ source('doc') }} / {{ upstream('agent_a') }}"


def test_expand_retriever_query_template_substitutions() -> None:
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "T={{ task() }} I={{ source('i') }} V={{ var('v') }}",
        default_query="ignored",
        task_stub="TASKSTUB",
        merged_vars={"v": "VV"},
        upstream_outputs={"i": "IN"},
    )
    assert "TASKSTUB" in s and "IN" in s and "VV" in s


def test_expand_retriever_query_template_tolerates_whitespace_variants() -> None:
    """Regression: the old literal ``str.replace`` only matched the exact
    ``{{ task() }}`` / ``{{ var('v') }}`` spacing and silently passed through
    any other spacing (e.g. no spaces, or extra spaces)."""
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "T={{task()}} V={{  var( 'v' )  }} V2={{var('v')}}",
        default_query="ignored",
        task_stub="TASKSTUB",
        merged_vars={"v": "VV"},
    )
    assert s == "T=TASKSTUB V=VV V2=VV"


def test_expand_retriever_query_template_unknown_var_passthrough() -> None:
    """A ``var()`` referencing a key absent from merged_vars is left untouched
    (same passthrough behavior as an unmatched ``source()``/``upstream()`` ref)."""
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "{{ var('missing') }}",
        default_query="ignored",
        task_stub="",
        merged_vars={},
    )
    assert s == "{{ var('missing') }}"


def test_expand_retriever_query_template_var_default_used_when_missing() -> None:
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "V={{ var('v', 'fallback') }}",
        default_query="ignored",
        task_stub="",
        merged_vars={},
    )
    assert s == "V=fallback"


def test_expand_retriever_query_template_blank_falls_back() -> None:
    from abt.core.compose import _expand_retriever_query_template

    assert (
        _expand_retriever_query_template(
            "   ",
            default_query="FALL",
            task_stub="",
            merged_vars={},
        )
        == "FALL"
    )


def test_expand_retriever_query_template_upstream_substitution() -> None:
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "Ctx={{ upstream('triage') }}",
        default_query="ignored",
        task_stub="",
        merged_vars={},
        upstream_outputs={"triage": "TRIAGE_OUTPUT"},
    )
    assert s == "Ctx=TRIAGE_OUTPUT"


def test_expand_retriever_query_template_source_substitution() -> None:
    """``source('name')`` in a retriever's query template resolves against the same
    predecessor-output dict as ``upstream('name')`` — same substitution, different
    naming convention."""
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "Ctx={{ source('slack_thread') }}",
        default_query="ignored",
        task_stub="",
        merged_vars={},
        upstream_outputs={"slack_thread": "THREAD_TEXT"},
    )
    assert s == "Ctx=THREAD_TEXT"


def test_expand_retriever_query_template_upstream_unknown_passthrough() -> None:
    """A name that isn't actually upstream is left as literal text."""
    from abt.core.compose import _expand_retriever_query_template

    s = _expand_retriever_query_template(
        "{{ upstream('missing') }}",
        default_query="ignored",
        task_stub="",
        merged_vars={},
        upstream_outputs={},
    )
    assert s == "{{ upstream('missing') }}"


def test_render_upstream_refs_substitutes_a_known_upstream_name() -> None:
    text = "Ticket context:\n{{ upstream('jira_ticket') }}"
    result = render_upstream_refs(text, {"jira_ticket": "DATA-123: prod db down"})
    assert result == "Ticket context:\nDATA-123: prod db down"


def test_render_upstream_refs_substitutes_a_known_source_name() -> None:
    text = "Thread:\n{{ source('slack_thread') }}"
    result = render_upstream_refs(text, {"slack_thread": "hi there"})
    assert result == "Thread:\nhi there"


def test_render_upstream_refs_leaves_unknown_names_as_literal_text() -> None:
    text = "{{ upstream('nope') }}"
    assert render_upstream_refs(text, {"other": "x"}) == text


def test_render_upstream_refs_is_a_noop_on_none() -> None:
    text = "{{ upstream('nope') }}"
    assert render_upstream_refs(text, None) == text


def test_run_retrievers_parallel_dry_run() -> None:
    r = MagicMock()
    r.type = "web_search"
    r.query_template = None
    out = run_retrievers_parallel(
        {"x": r},
        default_query="q",
        task_stub="",
        var_callable=VarCallable({}),
        profile=MagicMock(),
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=True,
    )
    assert "x" in out
    assert "dry-run" in out["x"].lower()


def test_run_retrievers_parallel_unknown_provider() -> None:
    r = MagicMock()
    r.type = "definitely_not_a_registered_retriever_type_xyz"
    r.query_template = None
    r.credentials_ns = ""
    with pytest.raises(ValueError, match="No retriever provider"):
        run_retrievers_parallel(
            {"bad": r},
            default_query="q",
            task_stub="",
            var_callable=VarCallable({}),
            profile=MagicMock(get_credentials=lambda _ns: {}),
            project_root=Path("/tmp"),
            providers_dir=None,
            dry_run=False,
        )


def test_call_retriever_passes_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    prov = MagicMock()
    prov.retrieve = MagicMock(return_value="ok")
    monkeypatch.setattr(
        "abt.core.compose.resolve_retriever_provider",
        lambda _t, providers_dir=None: prov,
    )
    r = MagicMock()
    r.type = "web_search"
    r.query_template = ""
    r.credentials_ns = "creds"
    r.config = {"max_results": 1}

    profile = MagicMock()
    profile.get_credentials = MagicMock(return_value={"k": "v"})

    run_retrievers_parallel(
        {"w": r},
        default_query="qq",
        task_stub="",
        var_callable=VarCallable({}),
        profile=profile,
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=False,
    )
    prov.retrieve.assert_called_once()
    _kwargs = prov.retrieve.call_args.kwargs
    assert _kwargs["query"] == "qq"
    assert _kwargs["credentials"] == {"k": "v"}


def test_enrich_with_retrievers_empty() -> None:
    assert enrich_with_retrievers("base", {}) == "base"


def test_enrich_with_retrievers_appends_blocks() -> None:
    out = enrich_with_retrievers("hi", {"r1": "A", "r2": "B"})
    assert out == ('hi\n\n<retrieved name="r1">\nA\n</retrieved>\n\n<retrieved name="r2">\nB\n</retrieved>')


def test_enrich_with_retrievers_sorts_retriever_names() -> None:
    out = enrich_with_retrievers("x", {"zebra": "Z", "alpha": "A"})
    assert out.index("alpha") < out.index("zebra")


def test_retrieved_payload_strips_leaked_tool_call_template() -> None:
    out = enrich_with_retrievers("hi", {"r1": '<invoke name="$FUNCTION_NAME">docs</invoke>'})
    assert "$FUNCTION_NAME" not in out
    assert "docs" in out


def test_call_retriever_warns_on_none_return(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``_call_retriever`` logs a warning when the provider returns ``None``."""
    import logging

    from abt.core.compose import _call_retriever

    prov = MagicMock()
    prov.retrieve = MagicMock(return_value=None)

    with caplog.at_level(logging.WARNING, logger="abt.core.compose"):
        result = _call_retriever(prov, query="q", config={}, project_root=Path("/tmp"), credentials={})

    assert result == ""
    assert any("None" in r.message for r in caplog.records)


def test_call_transformer_preserves_input_on_none_return(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``_call_transformer`` preserves input text when the provider returns ``None``."""
    import logging

    from abt.core.compose import _call_transformer

    prov = MagicMock()
    prov.transform = MagicMock(return_value=None)

    with caplog.at_level(logging.WARNING, logger="abt.core.compose"):
        result = _call_transformer(prov, text="hi", config={}, project_root=Path("/tmp"), credentials={})

    assert result == "hi"
    assert any("None" in r.message for r in caplog.records)


def test_run_retrievers_parallel_with_prompt_transform(monkeypatch: pytest.MonkeyPatch) -> None:
    prov = MagicMock()
    prov.retrieve = MagicMock(return_value="payload")
    monkeypatch.setattr(
        "abt.core.compose.resolve_retriever_provider",
        lambda _t, providers_dir=None: prov,
    )
    monkeypatch.setattr(
        "abt.core.compose.create_model",
        lambda *_a, **_k: MagicMock(),
    )
    applied: list[tuple[list[str], str]] = []

    def _apply(transforms: list[str], query: str, *, config: dict, model: object) -> list[str]:
        applied.append((transforms, query))
        return ["TQ"]

    monkeypatch.setattr("abt.core.compose.apply_prompt_transforms", _apply)
    r = MagicMock()
    r.type = "web_search"
    r.query_template = None
    r.credentials_ns = ""
    r.config = {}
    r.prompt_transform = ("llm_rewrite",)
    r.prompt_transform_config = {}
    profile = ProfileTarget.model_validate({"type": "bedrock", "model_id": "m", "region": "us-east-1"})
    run_retrievers_parallel(
        {"w": r},
        default_query="original",
        task_stub="",
        var_callable=VarCallable({}),
        profile=profile,
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=False,
    )
    assert applied == [(["llm_rewrite"], "original")]
    prov.retrieve.assert_called_once()
    assert prov.retrieve.call_args.kwargs["query"] == "TQ"
