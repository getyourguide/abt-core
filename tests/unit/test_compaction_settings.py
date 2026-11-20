"""Unit tests for context compaction settings mapping (no LLM / no graph).

Enablement is declared via the ``middleware:`` list; these tests cover the
YAML-dict → :class:`CompactionSettings` mapping and middleware construction.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from deepagents.backends import StateBackend
from deepagents.middleware.summarization import DEEPAGENTS_DEFAULT_SUMMARY_PROMPT, SummarizationToolMiddleware
from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from abt.infra import compaction as compaction_mod
from abt.infra.compaction import CompactionSettings, build_compaction_middleware


@tool
def echo_tool(text: str) -> str:
    """Echo."""
    return text


_count_tokens = compaction_mod._token_counter()


def settings_from_merged_dict(merged: dict) -> CompactionSettings:
    return CompactionSettings.model_validate(merged)


class _RecordingSummarizer:
    """Stands in for the summarizer class: records the kwargs ``build_compaction_middleware`` passes."""

    kwargs: dict[str, Any] = {}

    def __init__(self, model: Any, **kwargs: Any) -> None:
        type(self).kwargs = {"model": model, **kwargs}


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> type[_RecordingSummarizer]:
    monkeypatch.setattr(compaction_mod, "_compaction_summarizer_class", lambda: _RecordingSummarizer)
    return _RecordingSummarizer


def test_compaction_settings_defaults() -> None:
    s = CompactionSettings()
    assert s.trigger == 170_000
    assert s.keep_messages == 20
    assert s.clear_tool_results.enabled is False
    assert s.truncate_args.enabled is True
    assert s.truncate_args.trigger is None
    assert s.enable_manual_tool is False


def test_settings_from_dict_maps_fields() -> None:
    s = settings_from_merged_dict({"trigger": 50_000, "custom_instructions": "Keep SQL."})
    assert s.trigger == 50_000
    assert s.keep_messages == 20
    assert s.custom_instructions == "Keep SQL."


def test_settings_from_dict_trigger_defaults_when_absent() -> None:
    s = settings_from_merged_dict({})
    assert s.trigger == 170_000


def test_settings_from_dict_rejects_leftover_fraction_value() -> None:
    """A fraction value (e.g. 0.075) under the tokens-only `trigger` key must fail, not
    silently become trigger=1 (which would compact almost every turn)."""
    with pytest.raises(ValueError, match="fraction"):
        settings_from_merged_dict({"trigger": 0.075})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "lots", -5, {"enabled": True}])
def test_settings_from_dict_rejects_invalid_trigger(bad: object) -> None:
    with pytest.raises(ValueError, match="trigger"):
        settings_from_merged_dict({"trigger": bad})


def test_unknown_keys_are_rejected() -> None:
    with pytest.raises(ValueError, match="collapse"):
        settings_from_merged_dict({"collapse": {"enabled": False}})
    with pytest.raises(ValueError, match="gap_minutes"):
        settings_from_merged_dict({"clear_tool_results": {"gap_minutes": 5}})


def test_clamp_to_model_window_clamps_down_when_smaller() -> None:
    model = MagicMock()
    model.profile = {"max_input_tokens": 10_000}
    assert compaction_mod._clamp_to_model_window(170_000, model) == 9_000


def test_clamp_to_model_window_noop_when_unresolvable_or_larger() -> None:
    assert compaction_mod._clamp_to_model_window(170_000, object()) == 170_000
    model = MagicMock()
    model.profile = {"max_input_tokens": 500_000}
    assert compaction_mod._clamp_to_model_window(170_000, model) == 170_000


def test_clear_tool_results_sub_dict_maps_fields() -> None:
    s = settings_from_merged_dict({"clear_tool_results": {"enabled": True, "trigger": 30_000, "keep_recent": 3}})
    assert s.clear_tool_results.enabled is True
    assert s.clear_tool_results.trigger == 30_000
    assert s.clear_tool_results.keep_recent == 3


def test_build_passes_trigger_and_keep_to_the_summarizer(recorded: type[_RecordingSummarizer]) -> None:
    """The trigger is an absolute token count, independent of whichever model's window backs the agent."""
    build_compaction_middleware(CompactionSettings(trigger=75_000, keep_messages=7), model="m", backend="b")
    assert recorded.kwargs["model"] == "m"
    assert recorded.kwargs["backend"] == "b"
    assert recorded.kwargs["trigger"] == ("tokens", 75_000)
    assert recorded.kwargs["keep"] == ("messages", 7)
    assert recorded.kwargs["trim_tokens_to_summarize"] is None


def test_clamp_uses_agent_model_not_summarization_model(recorded: type[_RecordingSummarizer]) -> None:
    """When `model_id` overrides the summarization model, the safety clamp must still
    check the agent's own context window (`agent_model`), not the summarizer's."""
    summarizer_model = MagicMock()
    summarizer_model.profile = {"max_input_tokens": 1_000_000}  # large -- would not clamp
    agent_model = MagicMock()
    agent_model.profile = {"max_input_tokens": 10_000}  # small -- must clamp

    build_compaction_middleware(
        CompactionSettings(trigger=170_000), model=summarizer_model, backend="b", agent_model=agent_model
    )
    assert recorded.kwargs["trigger"] == ("tokens", 9_000)


def test_truncate_args_trigger_is_absolute_tokens(recorded: type[_RecordingSummarizer]) -> None:
    s = settings_from_merged_dict({"keep_messages": 4, "truncate_args": {"trigger": 20_000, "max_length": 500}})
    build_compaction_middleware(s, model="m", backend="b")
    assert recorded.kwargs["truncate_args_settings"] == {
        "trigger": ("tokens", 20_000),
        "keep": ("messages", 4),
        "max_length": 500,
    }


@pytest.mark.parametrize("truncate_args", [{}, {"enabled": False, "trigger": 20_000}])
def test_truncate_args_off_without_trigger_or_when_disabled(
    recorded: type[_RecordingSummarizer], truncate_args: dict
) -> None:
    build_compaction_middleware(settings_from_merged_dict({"truncate_args": truncate_args}), model="m", backend="b")
    assert recorded.kwargs["truncate_args_settings"]["trigger"] is None


def test_default_summary_prompt_is_the_deepagents_one(recorded: type[_RecordingSummarizer]) -> None:
    build_compaction_middleware(CompactionSettings(), model="m", backend="b")
    assert recorded.kwargs["summary_prompt"] == DEEPAGENTS_DEFAULT_SUMMARY_PROMPT


def test_custom_instructions_lead_the_prompt_and_braces_survive_formatting(
    recorded: type[_RecordingSummarizer],
) -> None:
    """The prompt is a ``str.format`` template: braces in instructions must not break it."""
    s = CompactionSettings(custom_instructions="Keep every `{table}` name verbatim.")
    build_compaction_middleware(s, model="m", backend="b")
    rendered = recorded.kwargs["summary_prompt"].format(messages="HISTORY")
    assert "Keep every `{table}` name verbatim." in rendered
    assert rendered.endswith(DEEPAGENTS_DEFAULT_SUMMARY_PROMPT.format(messages="HISTORY"))


def _real_build(**overrides: Any) -> list[Any]:
    return build_compaction_middleware(
        settings_from_merged_dict(overrides), model=FakeListChatModel(responses=["s"]), backend=StateBackend()
    )


def test_build_returns_only_the_summarizer_by_default() -> None:
    (summarizer,) = _real_build()
    assert type(summarizer).__name__ == "CompactionSummarizationMiddleware"


def test_summarizer_does_not_share_the_name_deepagents_matches_its_builtin_on() -> None:
    """A supervisor excludes the built-in summarizer by name, which would drop a same-named one."""
    (summarizer,) = _real_build()
    assert summarizer.name != "SummarizationMiddleware"


def test_manual_tool_is_added_after_the_summarizer_it_drives() -> None:
    summarizer, tool = _real_build(enable_manual_tool=True)
    assert isinstance(tool, SummarizationToolMiddleware)
    assert summarizer is not tool


def test_clear_tool_results_runs_inside_the_summarizer() -> None:
    """Inside, so the summarizer sees and offloads the original results and the edit counts summarized messages."""
    summarizer, clear = _real_build(
        clear_tool_results={"enabled": True, "trigger": 5_000, "keep_recent": 2, "exclude_tools": ["memory"]}
    )
    assert type(summarizer).__name__ == "CompactionSummarizationMiddleware"
    assert isinstance(clear, ContextEditingMiddleware)
    (edit,) = clear.edits
    assert isinstance(edit, ClearToolUsesEdit)
    assert (edit.trigger, edit.keep, tuple(edit.exclude_tools)) == (5_000, 2, ("memory",))


@pytest.mark.parametrize("bad", [True, False])
def test_boolean_trigger_is_rejected(bad: bool) -> None:
    with pytest.raises(ValueError, match="boolean"):
        settings_from_merged_dict({"trigger": bad})


def test_token_counter_is_tiktoken_based_and_counts_tool_calls_and_schemas() -> None:
    """chars/4 undercounts JSON-heavy traffic, so triggers would fire far above the configured number."""
    payload = '{"id": 1, "ok": true, "tags": [1, 2, 3, 4, 5]}' * 200
    messages = [HumanMessage("hi"), AIMessage("", tool_calls=[{"name": "t", "args": {"q": payload}, "id": "1"}])]

    plain = _count_tokens(messages)
    with_tool = _count_tokens(messages, tools=[echo_tool])

    assert plain > len(payload) // 4
    assert with_tool > plain


def test_token_counter_tolerates_special_token_lookalikes() -> None:
    assert _count_tokens([ToolMessage("a <|endoftext|> b", tool_call_id="1")]) > 0


def test_token_counter_counts_list_content_messages() -> None:
    blocks = [{"type": "text", "text": "word " * 500}]
    assert _count_tokens([HumanMessage(content=blocks)]) > 400


def test_token_counter_survives_provider_native_tool_dicts() -> None:
    """A tool shape LangChain cannot convert must not fail every model call."""
    assert _count_tokens([HumanMessage("a")], tools=[{"foo": "bar"}, {"type": "web_search_20250305", "name": "ws"}]) > 0


def test_token_counter_counts_reasoning_blocks_that_text_skips() -> None:
    thinking = AIMessage(content=[{"type": "thinking", "thinking": "hmm " * 500}, {"type": "text", "text": "ok"}])
    assert _count_tokens([thinking]) > 400


def test_token_counter_converts_each_tool_schema_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    real = compaction_mod._schema_tokens
    monkeypatch.setattr(compaction_mod, "_schema_tokens", lambda tool: calls.append(tool) or real(tool))
    counter = compaction_mod._token_counter()
    counter([], tools=[echo_tool])
    counter([], tools=[echo_tool])
    assert len(calls) == 1
