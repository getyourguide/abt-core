from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware.types import AgentMiddleware

from abt.infra.rubric import (
    RubricSettings,
    _StaticRubricSeedMiddleware,
    build_rubric_middleware,
)


def settings_from_merged_dict(merged: dict[str, Any]) -> RubricSettings:
    return RubricSettings.model_validate(merged)


class TestSettingsFromMergedDict:
    def test_defaults(self):
        settings = settings_from_merged_dict({})
        assert settings.rubric is None

    def test_parses_rubric(self):
        settings = settings_from_merged_dict({"rubric": "1. Is it complete?\n2. Is it evidenced?"})
        assert settings.rubric == "1. Is it complete?\n2. Is it evidenced?"

    def test_none_rubric_stays_none(self):
        settings = settings_from_merged_dict({"rubric": None})
        assert settings.rubric is None

    def test_transcript_caps_default_to_none(self):
        settings = settings_from_merged_dict({})
        assert settings.max_transcript_messages is None
        assert settings.max_transcript_chars_per_message is None

    def test_parses_transcript_caps(self):
        settings = settings_from_merged_dict(
            {"max_transcript_messages": 60, "max_transcript_chars_per_message": 12_000}
        )
        assert settings.max_transcript_messages == 60
        assert settings.max_transcript_chars_per_message == 12_000

    @pytest.mark.parametrize(
        "config",
        [
            {"max_transcript_messages": 1_000},
            {"max_transcript_chars_per_message": 999_999},
            {"max_transcript_messages": "not-a-number"},
            {"max_iterations": 0},
        ],
    )
    def test_out_of_range_or_invalid_values_are_rejected(self, config):
        with pytest.raises(ValueError, match=next(iter(config))):
            settings_from_merged_dict(config)

    def test_minus_one_bypasses_clamp_for_unlimited(self):
        settings = settings_from_merged_dict({"max_transcript_messages": -1, "max_transcript_chars_per_message": -1})
        assert settings.max_transcript_messages == -1
        assert settings.max_transcript_chars_per_message == -1


class TestStaticRubricSeedMiddleware:
    def test_seeds_rubric_when_absent(self):
        mw = _StaticRubricSeedMiddleware("1. Is it complete?")
        update = mw.before_agent({}, runtime=None)
        assert update == {"rubric": "1. Is it complete?"}

    def test_does_not_override_existing_rubric(self):
        mw = _StaticRubricSeedMiddleware("1. Is it complete?")
        update = mw.before_agent({"rubric": "caller-supplied"}, runtime=None)
        assert update is None

    def test_is_agent_middleware_subclass(self):
        # create_agent detects overridden hooks via identity checks against
        # AgentMiddleware (e.g. `type(m).before_agent is not AgentMiddleware.before_agent`)
        # and reads `m.name` unconditionally; a plain class crashes create_agent.
        mw = _StaticRubricSeedMiddleware("1. Is it complete?")
        assert isinstance(mw, AgentMiddleware)
        assert mw.name == "_StaticRubricSeedMiddleware"

    def test_compiles_in_create_agent(self):
        from deepagents import RubricMiddleware
        from langchain.agents import create_agent

        mw = _StaticRubricSeedMiddleware("1. Is it complete?")
        grader = RubricMiddleware(model="anthropic:claude-haiku-4-5", max_iterations=1)
        agent = create_agent(model="anthropic:claude-haiku-4-5", tools=[], middleware=[mw, grader])
        assert agent is not None


class TestBuildRubricMiddleware:
    def test_no_static_rubric_returns_grader_only(self):
        result = build_rubric_middleware(RubricSettings(), model="fake-model")
        assert len(result) == 1

    def test_static_rubric_prepends_seed_middleware(self):
        settings = RubricSettings(rubric="1. Is it complete?")
        result = build_rubric_middleware(settings, model="fake-model")
        assert len(result) == 2
        assert isinstance(result[0], _StaticRubricSeedMiddleware)

    def test_no_transcript_caps_returns_plain_rubric_middleware(self):
        from deepagents import RubricMiddleware

        result = build_rubric_middleware(RubricSettings(), model="fake-model")
        assert type(result[0]) is RubricMiddleware

    def test_transcript_cap_returns_bounded_subclass(self):
        from deepagents import RubricMiddleware

        settings = RubricSettings(max_transcript_chars_per_message=20_000)
        result = build_rubric_middleware(settings, model="fake-model")
        grader = result[0]
        assert isinstance(grader, RubricMiddleware)
        assert type(grader) is not RubricMiddleware


class TestBoundedTranscriptCap:
    def _build_state(self, long_text: str) -> dict:
        from langchain_core.messages import AIMessage, HumanMessage

        return {
            "rubric": "1. Is the answer complete?",
            "messages": [
                HumanMessage(content="please investigate the alert"),
                AIMessage(content=long_text),
            ],
        }

    def test_long_message_not_truncated_when_cap_raised(self):
        settings = RubricSettings(max_transcript_chars_per_message=20_000)
        grader = build_rubric_middleware(settings, model="fake-model")[0]
        long_text = "x" * 10_000
        payload = grader._build_grader_payload(self._build_state(long_text), iteration=1)
        assert long_text in payload
        assert "...(truncated)" not in payload

    def test_minus_one_disables_truncation_entirely(self):
        settings = RubricSettings(
            max_transcript_messages=-1,
            max_transcript_chars_per_message=-1,
        )
        grader = build_rubric_middleware(settings, model="fake-model")[0]
        long_text = "x" * 100_000
        payload = grader._build_grader_payload(self._build_state(long_text), iteration=1)
        assert long_text in payload
        assert "...(truncated)" not in payload

    def test_default_cap_still_truncates_when_not_configured(self):
        from deepagents import RubricMiddleware

        grader = RubricMiddleware(model="fake-model", max_iterations=1)
        long_text = "x" * 10_000
        payload = grader._build_grader_payload(self._build_state(long_text), iteration=1)
        assert "...(truncated)" in payload
        assert long_text not in payload

    def test_module_constants_restored_after_bounded_call(self):
        from deepagents.middleware import rubric as deepagents_rubric

        settings = RubricSettings(max_transcript_chars_per_message=20_000)
        grader = build_rubric_middleware(settings, model="fake-model")[0]
        grader._build_grader_payload(self._build_state("x" * 10_000), iteration=1)
        assert deepagents_rubric._MAX_TRANSCRIPT_MESSAGES == 30
        assert deepagents_rubric._MAX_TRANSCRIPT_CHARS_PER_MESSAGE == 4_000

    def test_grader_input_forwards_correction_without_typeerror(self):
        """`_grader_input` calls `_build_grader_payload(state, iteration, correction)` with
        3 positional args; the bounded override must accept that same signature."""
        settings = RubricSettings(max_transcript_chars_per_message=20_000)
        grader = build_rubric_middleware(settings, model="fake-model")[0]
        grader_input = grader._grader_input(self._build_state("x" * 100), 1, "please redo the summary")
        assert "please redo the summary" in grader_input["messages"][0].content

    def test_concurrent_calls_do_not_leak_caps_across_threads(self):
        """Two graders with different caps, called from separate threads at once,
        must each see their own cap rather than whichever patched the module last."""
        import threading

        from deepagents.middleware import rubric as deepagents_rubric

        settings_a = RubricSettings(max_transcript_chars_per_message=20_000)
        settings_b = RubricSettings(max_transcript_chars_per_message=1_000)
        grader_a = build_rubric_middleware(settings_a, model="fake-model")[0]
        grader_b = build_rubric_middleware(settings_b, model="fake-model")[0]

        long_text = "x" * 10_000
        results: dict[str, str] = {}
        start = threading.Barrier(2)

        def _call(name: str, grader: Any, text: str) -> None:
            start.wait()
            results[name] = grader._build_grader_payload(self._build_state(text), iteration=1)

        t1 = threading.Thread(target=_call, args=("a", grader_a, long_text))
        t2 = threading.Thread(target=_call, args=("b", grader_b, long_text))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert long_text in results["a"]
        assert "...(truncated)" not in results["a"]
        assert "...(truncated)" in results["b"]
        assert deepagents_rubric._MAX_TRANSCRIPT_MESSAGES == 30
        assert deepagents_rubric._MAX_TRANSCRIPT_CHARS_PER_MESSAGE == 4_000
