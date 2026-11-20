"""Unit tests for ``abt.retrievers.prompt_transform``."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from abt.retrievers.prompt_transform import (
    HyDETransform,
    LLMRewriteTransform,
    MultiQueryTransform,
    StepBackTransform,
    _render_template,
    _template_for,
    apply_prompt_transforms,
    log_prompt_transform,
    parse_multi_query_lines,
    resolve_prompt_transform,
)


def _fake_model(content: str) -> MagicMock:
    m = MagicMock()
    m.invoke = MagicMock(return_value=MagicMock(content=content))
    return m


def test_llm_rewrite_default_prompt_used() -> None:
    model = _fake_model("clean query")
    LLMRewriteTransform().transform(["hello world"], config={}, model=model)
    msgs = model.invoke.call_args[0][0]
    assert len(msgs) == 1
    body = getattr(msgs[0], "content", str(msgs[0]))
    assert "hello world" in body
    assert "Return ONLY the rewritten" in body


def test_llm_rewrite_custom_prompt_override() -> None:
    model = _fake_model("x")
    LLMRewriteTransform().transform(["q"], config={"prompts": {"llm_rewrite": "CUSTOM {query} END"}}, model=model)
    body = model.invoke.call_args[0][0][0].content
    assert body == "CUSTOM q END"


@pytest.mark.parametrize(
    "reasoning",
    [
        {"type": "thinking", "thinking": "", "signature": "CAQSuREKEAgSGAI4AUII"},
        {"type": "reasoning_content", "reasoning_content": {"text": "hmm", "signature": "EtwHCoQB"}},
    ],
    ids=["anthropic-thinking", "bedrock-reasoning_content"],
)
def test_llm_rewrite_drops_reasoning_blocks(reasoning: dict) -> None:
    model = MagicMock()
    model.invoke = MagicMock(return_value=MagicMock(content=[reasoning, {"type": "text", "text": "clean query"}]))
    out = LLMRewriteTransform().transform(["hello"], config={}, model=model)
    assert out == ["clean query"]


def test_multi_query_text_blocks_stay_on_separate_lines() -> None:
    model = MagicMock()
    model.invoke = MagicMock(
        return_value=MagicMock(
            content=[
                {"type": "thinking", "thinking": "", "signature": "CAQS"},
                {"type": "text", "text": "1. latency"},
                {"type": "text", "text": "2. availability"},
            ]
        )
    )
    out = MultiQueryTransform().transform(["q"], config={"include_original": False}, model=model)
    assert out == ["latency", "availability"]


def test_llm_rewrite_returns_one_per_input() -> None:
    model = _fake_model("a")
    out = LLMRewriteTransform().transform(["q1", "q2"], config={}, model=model)
    assert out == ["a", "a"]
    assert model.invoke.call_count == 2


def test_step_back_default_prompt_used() -> None:
    model = _fake_model("broad")
    StepBackTransform().transform(["specific"], config={}, model=model)
    body = model.invoke.call_args[0][0][0].content
    assert "specific" in body
    assert "broader question" in body.lower()


def test_step_back_custom_prompt() -> None:
    model = _fake_model("out")
    StepBackTransform().transform(["in"], config={"prompts": {"step_back": "X{query}Y"}}, model=model)
    assert model.invoke.call_args[0][0][0].content == "XinY"


def test_hyde_default_prompt() -> None:
    model = _fake_model("passage")
    HyDETransform().transform(["why"], config={}, model=model)
    body = model.invoke.call_args[0][0][0].content
    assert "why" in body
    assert "passage" in body.lower() or "document" in body.lower()


def test_hyde_custom_prompt() -> None:
    model = _fake_model("z")
    HyDETransform().transform(["q"], config={"prompts": {"hyde": "H{query}"}}, model=model)
    assert model.invoke.call_args[0][0][0].content == "Hq"


def test_multi_query_default_prompt_num_variants() -> None:
    model = _fake_model("v1\nv2\nv3")
    out = MultiQueryTransform().transform(["orig"], config={}, model=model)
    body = model.invoke.call_args[0][0][0].content
    assert "3 different search" in body or "Generate 3" in body
    assert "orig" in out
    assert "v1" in out and "v2" in out and "v3" in out


def test_multi_query_custom_prompt() -> None:
    model = _fake_model("a\nb")
    out = MultiQueryTransform().transform(
        ["o"], config={"prompts": {"multi_query": "M {query} {num_variants}"}}, model=model
    )
    assert model.invoke.call_args[0][0][0].content == "M o 3"
    assert "o" in out


def test_multi_query_num_variants_config() -> None:
    model = _fake_model("a\nb\nc\nd\ne\nf")
    out = MultiQueryTransform().transform(["o"], config={"num_variants": 5}, model=model)
    assert len([x for x in out if x.startswith(("a", "b", "c", "d", "e", "f"))]) >= 5


def test_multi_query_include_original_false() -> None:
    model = _fake_model("only1\nonly2\nonly3")
    out = MultiQueryTransform().transform(["orig"], config={"include_original": False}, model=model)
    assert "orig" not in out
    assert set(out) >= {"only1", "only2", "only3"}


def test_multi_query_parses_newlines() -> None:
    model = _fake_model("q1\nq2\nq3")
    out = MultiQueryTransform().transform(["o"], config={"include_original": False, "num_variants": 3}, model=model)
    assert out == ["q1", "q2", "q3"]


def test_multi_query_strips_empty_lines() -> None:
    assert parse_multi_query_lines("a\n\n\nb", max_lines=10) == ["a", "b"]


def test_multi_query_numbered_list() -> None:
    assert parse_multi_query_lines("1. first\n2. second", max_lines=10) == ["first", "second"]


def test_chain_step_back_then_multi_query() -> None:
    model = MagicMock()

    def _invoke(msgs):
        text = msgs[0].content
        if "broader question" in text.lower() or "Specific question" in text:
            return MagicMock(content="broad topic")
        return MagicMock(content="m1\nm2\nm3")

    model.invoke = MagicMock(side_effect=_invoke)
    out = apply_prompt_transforms(
        ["step_back", "multi_query"],
        "Why pod x?",
        config={"include_original": False, "num_variants": 3},
        model=model,
    )
    assert model.invoke.call_count == 2
    assert len(out) >= 3


def test_chain_llm_rewrite_then_multi_query() -> None:
    model = MagicMock()
    n = [0]

    def _invoke(msgs):
        n[0] += 1
        if n[0] == 1:
            return MagicMock(content="rewritten")
        return MagicMock(content="a\nb")

    model.invoke = MagicMock(side_effect=_invoke)
    out = apply_prompt_transforms(
        ["llm_rewrite", "multi_query"],
        "raw",
        config={"include_original": False, "num_variants": 2},
        model=model,
    )
    assert n[0] == 2
    assert "rewritten" in out or "a" in out


def test_chain_two_1to1() -> None:
    model = MagicMock()
    model.invoke = MagicMock(side_effect=[MagicMock(content="s1"), MagicMock(content="s2")])
    out = apply_prompt_transforms(["step_back", "llm_rewrite"], "q", config={}, model=model)
    assert out == ["s2"]
    assert model.invoke.call_count == 2


def test_chain_passes_same_config() -> None:
    model = MagicMock()
    model.invoke = MagicMock(side_effect=[MagicMock(content="a"), MagicMock(content="b\nc")])
    cfg = {"foo": 1, "include_original": False, "num_variants": 2}
    apply_prompt_transforms(["llm_rewrite", "multi_query"], "q", config=cfg, model=model)
    assert model.invoke.call_count == 2


def test_apply_empty_chain_returns_original() -> None:
    model = MagicMock()
    assert apply_prompt_transforms([], "hello", config={}, model=model) == ["hello"]
    model.invoke.assert_not_called()


def test_unknown_strategy_raises() -> None:
    with pytest.raises(ValueError, match="Unknown prompt_transform"):
        apply_prompt_transforms(["nope"], "q", config={}, model=_fake_model("x"))


def test_resolve_builtin_names() -> None:
    assert resolve_prompt_transform("llm_rewrite") is not None
    assert resolve_prompt_transform("bad") is None


def test_transform_empty_query_falls_back() -> None:
    model = _fake_model("")
    out = LLMRewriteTransform().transform([""], config={}, model=model)
    assert out == [""]


def test_model_uses_invoke_not_ainvoke() -> None:
    model = MagicMock()
    model.invoke = MagicMock(return_value=MagicMock(content="ok"))
    model.ainvoke = MagicMock()
    LLMRewriteTransform().transform(["q"], config={}, model=model)
    model.invoke.assert_called_once()
    model.ainvoke.assert_not_called()


def test_render_template_unknown_placeholder_raises_clear_error() -> None:
    """Template references a placeholder that is not passed as a kwarg → clear ValueError."""
    with pytest.raises(ValueError, match="missing placeholder"):
        _render_template("llm_rewrite", "search {keywords}", query="q")


def test_render_template_missing_num_variants_raises_clear_error() -> None:
    """multi_query template referencing {num_variants} without that kwarg → clear ValueError."""
    with pytest.raises(ValueError, match="missing placeholder"):
        _render_template("multi_query", "{query} give {num_variants}", query="q")


def test_log_prompt_transform_unified_format(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="abt.retrievers.prompt_transform")
    log_prompt_transform("test_event", strategy="llm_rewrite", idx=0)
    assert "[PROMPT_TRANSFORM] test_event" in caplog.text
    assert "strategy='llm_rewrite'" in caplog.text


# ---------------------------------------------------------------------------
# _template_for: resolution order
# ---------------------------------------------------------------------------


def test_template_for_uses_per_step_prompts_dict() -> None:
    cfg = {"prompts": {"llm_rewrite": "PER_STEP {query}"}}
    assert _template_for("llm_rewrite", cfg, "DEFAULT") == "PER_STEP {query}"


def test_template_for_falls_back_to_default_when_empty() -> None:
    assert _template_for("llm_rewrite", {}, "DEFAULT") == "DEFAULT"
    assert _template_for("llm_rewrite", {"prompts": {}}, "DEFAULT") == "DEFAULT"
    assert _template_for("llm_rewrite", {"prompts": {"llm_rewrite": ""}}, "DEFAULT") == "DEFAULT"
    assert _template_for("llm_rewrite", {"prompts": {"llm_rewrite": "  "}}, "DEFAULT") == "DEFAULT"


def test_template_for_does_not_leak_across_strategies() -> None:
    cfg = {"prompts": {"llm_rewrite": "A {query}", "multi_query": "B {query} {num_variants}"}}
    assert _template_for("llm_rewrite", cfg, "DEFAULT_R") == "A {query}"
    assert _template_for("multi_query", cfg, "DEFAULT_M") == "B {query} {num_variants}"
    assert _template_for("step_back", cfg, "DEFAULT_SB") == "DEFAULT_SB"


# ---------------------------------------------------------------------------
# Per-step prompts wired through transforms
# ---------------------------------------------------------------------------


def test_per_step_prompt_reaches_llm_rewrite() -> None:
    model = _fake_model("result")
    LLMRewriteTransform().transform(
        ["q"],
        config={"prompts": {"llm_rewrite": "CUSTOM {query}"}},
        model=model,
    )
    assert model.invoke.call_args[0][0][0].content == "CUSTOM q"


def test_per_step_prompt_reaches_step_back() -> None:
    model = _fake_model("result")
    StepBackTransform().transform(
        ["q"],
        config={"prompts": {"step_back": "SB {query}"}},
        model=model,
    )
    assert model.invoke.call_args[0][0][0].content == "SB q"


def test_per_step_prompt_reaches_hyde() -> None:
    model = _fake_model("result")
    HyDETransform().transform(
        ["q"],
        config={"prompts": {"hyde": "HY {query}"}},
        model=model,
    )
    assert model.invoke.call_args[0][0][0].content == "HY q"


def test_per_step_prompt_reaches_multi_query() -> None:
    model = _fake_model("a\nb")
    MultiQueryTransform().transform(
        ["q"],
        config={"prompts": {"multi_query": "MQ {query} {num_variants}"}, "num_variants": 2},
        model=model,
    )
    assert model.invoke.call_args[0][0][0].content == "MQ q 2"


def test_chain_each_step_gets_its_own_prompt() -> None:
    """In a [llm_rewrite, multi_query] chain each step must see its own instruction."""
    prompts_seen: list[str] = []

    def _invoke(msgs):
        prompts_seen.append(msgs[0].content)
        if len(prompts_seen) == 1:
            return MagicMock(content="keywords")
        return MagicMock(content="v1\nv2")

    model = MagicMock()
    model.invoke = MagicMock(side_effect=_invoke)

    apply_prompt_transforms(
        ["llm_rewrite", "multi_query"],
        "raw task",
        config={
            "include_original": False,
            "num_variants": 2,
            "prompts": {
                "llm_rewrite": "REWRITE: {query}",
                "multi_query": "VARIANTS ({num_variants}): {query}",
            },
        },
        model=model,
    )

    assert len(prompts_seen) == 2
    assert prompts_seen[0] == "REWRITE: raw task"
    assert prompts_seen[1] == "VARIANTS (2): keywords"


def test_chain_no_per_step_falls_back_to_builtin() -> None:
    """Without prompts.<strategy>, each step uses its own built-in instruction."""
    prompts_seen: list[str] = []

    def _invoke(msgs):
        prompts_seen.append(msgs[0].content)
        if len(prompts_seen) == 1:
            return MagicMock(content="kw")
        return MagicMock(content="x\ny")

    model = MagicMock()
    model.invoke = MagicMock(side_effect=_invoke)

    apply_prompt_transforms(
        ["llm_rewrite", "multi_query"],
        "q",
        config={"include_original": False, "num_variants": 2},
        model=model,
    )

    assert "Return ONLY the rewritten" in prompts_seen[0]
    assert "Generate 2 different" in prompts_seen[1]
