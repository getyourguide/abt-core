"""Unit tests for prompt construction helpers."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from abt.infra.llm.prompt_builder import build_messages


def test_build_messages_injects_thread_context_verbatim():
    thread = "some upstream findings"
    messages = build_messages("run", thread_context=thread)
    assert isinstance(messages[0], HumanMessage)
    assert messages[0].content == thread
    assert messages[-1].content == "run"


def test_build_messages_prepends_few_shots():
    few = [HumanMessage(content="few")]
    messages = build_messages("prompt", few_shots=few)
    assert len(messages) == 2
    assert messages[0].content == "few"
    assert messages[1].content == "prompt"


# --- No own turn: the upstream context IS the task -------------------------------------------
#
# A workflow node declaring no ``prompts:``/``sources:`` inherits ``""`` from
# ``dispatch_run.workflow_phase._entry_prompt``. It must get exactly one user turn whose content
# is the real work — never "context-only background" plus a content-free go-signal, which merges
# into a single self-contradictory turn (see test_..._is_not_self_contradictory below).


def test_build_messages_without_own_turn_promotes_context_to_the_task():
    messages = build_messages("", thread_context="<upstream_agent name='x'>findings</upstream_agent>")
    assert len(messages) == 1
    body = messages[0].content
    assert "findings" in body
    # The two halves of the old contradiction must both be gone.
    assert "context-only background" not in body
    assert "Proceed with your task." not in body
    # No wrapper, no lead — the raw context is the message.
    assert body == "<upstream_agent name='x'>findings</upstream_agent>"


def test_build_messages_treats_whitespace_only_prompt_as_no_own_turn():
    messages = build_messages("   \n  ", thread_context="ctx")
    assert len(messages) == 1
    assert "context-only background" not in messages[0].content


def test_build_messages_without_own_turn_or_context_falls_back_to_go_signal():
    """Nothing real to say and the API still needs a user turn — the one legitimate synthetic."""
    messages = build_messages("")
    assert len(messages) == 1
    assert messages[0].content == "Proceed with your task."


def test_build_messages_without_own_turn_keeps_context_as_final_turn_after_few_shots():
    few = [HumanMessage(content="example in"), AIMessage(content="example out")]
    messages = build_messages("", thread_context="real work", few_shots=few)
    assert len(messages) == 3
    assert isinstance(messages[-1], HumanMessage)
    assert "real work" in messages[-1].content


def test_build_messages_without_own_turn_handles_fan_in_multi_upstream_context():
    """A join/fan-in node's thread_context is several concatenated `<upstream_agent>` blocks
    (``workflow_executor``'s ``"\\n\\n".join(context_blocks)``), not just one. The wording must
    stay sensible regardless of how many predecessors contributed, since abt-core has no way to
    know at this layer whether it's one predecessor or five."""
    ctx = (
        '<upstream_agent name="left">left findings</upstream_agent>\n\n'
        '<upstream_agent name="right">right findings</upstream_agent>'
    )
    messages = build_messages("", thread_context=ctx)
    assert len(messages) == 1
    body = messages[0].content
    assert "left findings" in body and "right findings" in body
    assert "context-only background" not in body
    assert "Proceed with your task." not in body


def test_build_messages_with_own_turn_keeps_context_verbatim_with_no_label():
    """A real task follows in its own turn, so the context turn needs no wrapper or label."""
    messages = build_messages("do the thing", thread_context="ctx")
    assert len(messages) == 2
    assert messages[0].content == "ctx"
    assert messages[1].content == "do the thing"


def test_build_messages_without_own_turn_is_not_self_contradictory_after_provider_merge():
    """The regression this whole change exists to prevent, asserted against the real provider.

    ``langchain_anthropic._merge_messages`` collapses consecutive ``HumanMessage``s into one
    user turn. Under the old shape that turn said "this is context-only background" and then
    supplied no task, so a model answering "I don't see a question" was behaving correctly.
    Pinning it here because the defect is invisible at the ``build_messages`` level — it only
    appears after the provider merges.
    """
    pytest.importorskip("langchain_anthropic")
    from langchain_anthropic.chat_models import _merge_messages

    merged = _merge_messages(build_messages("", thread_context="the actual work"))

    assert len(merged) == 1, "must be a single user turn"
    text = "".join(
        block.get("text", "") if isinstance(block, dict) else str(block)
        for block in (merged[0].content if isinstance(merged[0].content, list) else [merged[0].content])
    )
    assert "the actual work" in text
    assert "context-only background" not in text
    assert "Proceed with your task." not in text


def test_build_messages_without_own_turn_is_one_user_message_on_openai_wire():
    """Same defect, different provider: OpenAI does *not* merge consecutive user messages.

    abt-core is provider-agnostic, so the fix must not depend on Anthropic's merging. Under the
    old shape OpenAI received two user messages, the second of which ("Proceed with your task.")
    carried no task at all — the contradiction is if anything plainer here than under a merge.

    ``langchain-openai`` is an optional extra (``pyproject.toml``'s ``[project.optional-dependencies]``
    ``openai`` group), not installed in every CI job — skip rather than fail where it's absent.
    """
    pytest.importorskip("langchain_openai")
    from langchain_openai.chat_models.base import _convert_message_to_dict

    wire = [_convert_message_to_dict(m) for m in build_messages("", thread_context="the actual work")]

    assert len(wire) == 1, "must be a single user message on providers that do not merge"
    assert wire[0]["role"] == "user"
    assert "the actual work" in wire[0]["content"]
    assert "Proceed with your task." not in wire[0]["content"]


def test_build_messages_with_own_turn_survives_provider_merge_with_task_last():
    """The two-message path still merges into one turn — fine, because a real task is in it."""
    pytest.importorskip("langchain_anthropic")
    from langchain_anthropic.chat_models import _merge_messages

    merged = _merge_messages(build_messages("do the thing", thread_context="ctx"))
    assert len(merged) == 1
    text = "".join(
        block.get("text", "") if isinstance(block, dict) else str(block)
        for block in (merged[0].content if isinstance(merged[0].content, list) else [merged[0].content])
    )
    assert text.rstrip().endswith("do the thing")
