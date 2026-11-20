"""Unit tests for built-in workflow transformer providers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from abt.core.compose import run_transformers
from abt.evaluation.judge import Verdict, Verdicts
from abt.profiles.models import ProfileTarget
from abt.transformers.builtin_providers import (
    assert_transformer,
    json_extract_transformer,
    llm_guard_transformer,
    llm_rewrite_transformer,
    pii_redact_transformer,
    regex_replace_transformer,
)
from abt.transformers.registry import TransformBlockedError, TransformSkippedError


@dataclass(frozen=True)
class _Transformer:
    """Duck-typed stand-in for the adapter ``run_transformers`` consumes (see ``abt.exposures.firing``)."""

    unique_id: str
    name: str
    type: str
    credentials_ns: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    prompt_template: str | None = None
    model_id: str | None = None
    temperature: float | None = None


def test_pii_redact_email_redact() -> None:
    out = pii_redact_transformer.transform(
        text="mail me at user@example.com please",
        config={"types": ["email"], "strategy": "redact"},
        project_root=Path("/tmp"),
        credentials={},
    )
    assert "user@example.com" not in out
    assert "[REDACTED_EMAIL]" in out


def test_pii_redact_block() -> None:
    with pytest.raises(TransformBlockedError):
        pii_redact_transformer.transform(
            text="x@y.co",
            config={"types": ["email"], "strategy": "block"},
            project_root=Path("/tmp"),
            credentials={},
        )


def test_regex_replace() -> None:
    out = regex_replace_transformer.transform(
        text="foo123bar",
        config={"pattern": r"\d+", "replacement": "N"},
        project_root=Path("/tmp"),
        credentials={},
    )
    assert out == "fooNbar"


def test_assert_contains_pass_and_block() -> None:
    assert (
        assert_transformer.transform(
            text="hello OK world",
            config={"checks": {"contains": ["OK"]}, "on_fail": "block"},
            project_root=Path("/tmp"),
            credentials={},
        )
        == "hello OK world"
    )
    with pytest.raises(TransformBlockedError):
        assert_transformer.transform(
            text="nope",
            config={"checks": {"contains": ["OK"]}, "on_fail": "block"},
            project_root=Path("/tmp"),
            credentials={},
        )


def test_assert_warn(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("WARNING")
    out = assert_transformer.transform(
        text="nope",
        config={"checks": {"contains": ["ZZZ"]}, "on_fail": "warn"},
        project_root=Path("/tmp"),
        credentials={},
    )
    assert out == "nope"
    assert "assert transformer warnings" in caplog.text


def test_assert_skip_raises_transform_skipped_not_blocked(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    with pytest.raises(TransformSkippedError) as exc_info:
        assert_transformer.transform(
            text="nope",
            config={"checks": {"contains": ["OK"]}, "on_fail": "skip"},
            project_root=Path("/tmp"),
            credentials={},
        )
    assert "assert failed" in str(exc_info.value)
    assert "skipped exposures" in caplog.text


def test_assert_invalid_on_fail_raises_value_error() -> None:
    with pytest.raises(ValueError, match="on_fail must be"):
        assert_transformer.transform(
            text="anything",
            config={"checks": {"contains": ["OK"]}, "on_fail": "explode"},
            project_root=Path("/tmp"),
            credentials={},
        )


def test_assert_runs_the_shared_text_checks() -> None:
    config = {
        "checks": {
            "not_contains": ["error"],
            "matches": ["(?m)^## "],
            "json_schema": {"type": "object", "required": ["status"]},
            "python": ["len(text) < 100"],
        }
    }
    with pytest.raises(TransformBlockedError) as exc_info:
        assert_transformer.transform(text='## {"x": 1} error', config=config, project_root=Path("/tmp"), credentials={})
    message = str(exc_info.value)
    assert 'does not contain "error": found' in message
    assert "'status' is a required property" in message
    assert "matches /" not in message and "python" not in message


@pytest.mark.parametrize("checks", [[{"type": "contains", "value": "OK"}], {"says": ["is polite"]}, {}])
def test_assert_rejects_checks_it_cannot_run(checks: object) -> None:
    with pytest.raises(ValueError, match="config.checks"):
        assert_transformer.transform(text="x", config={"checks": checks}, project_root=Path("/tmp"), credentials={})


def test_json_extract_plain_and_schema(tmp_path: Path) -> None:
    out = json_extract_transformer.transform(
        text='{"a": 1}',
        config={},
        project_root=tmp_path,
        credentials={},
    )
    assert json.loads(out) == {"a": 1}

    schema_path = tmp_path / "s.json"
    schema_path.write_text(json.dumps({"type": "object", "required": ["a"]}), encoding="utf-8")
    json_extract_transformer.transform(
        text='{"a": 1}',
        config={"schema_file": "s.json"},
        project_root=tmp_path,
        credentials={},
    )
    with pytest.raises(TransformBlockedError):
        json_extract_transformer.transform(
            text='{"b": 1}',
            config={"schema_file": "s.json"},
            project_root=tmp_path,
            credentials={},
        )


def test_json_extract_schema_file_must_stay_inside_project_root(tmp_path: Path) -> None:
    inner = tmp_path / "inner"
    inner.mkdir()
    (tmp_path / "outside.json").write_text(json.dumps({"type": "object"}), encoding="utf-8")
    with pytest.raises(ValueError, match="within project root"):
        json_extract_transformer.transform(
            text="{}",
            config={"schema_file": "../outside.json"},
            project_root=inner,
            credentials={},
        )


def test_json_extract_invalid_schema_file_raises_valueerror(tmp_path: Path) -> None:
    bad = tmp_path / "bad.schema.json"
    bad.write_text('{"type": 1}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid JSON Schema"):
        json_extract_transformer.transform(
            text="{}",
            config={"schema_file": "bad.schema.json"},
            project_root=tmp_path,
            credentials={},
        )


def test_llm_rewrite_uses_injected_model() -> None:
    class _M:
        def invoke(self, _messages):
            return SimpleNamespace(content="REWRITTEN")

    out = llm_rewrite_transformer.transform(
        text="orig",
        config={"_llm_rewrite_prompt": "Return fixed.", "_model": _M()},
        project_root=Path("/tmp"),
        credentials={},
    )
    assert out == "REWRITTEN"


#: Reasoning blocks as each provider returns them ahead of the answer: neither carries a ``text`` key.
_REASONING_BLOCKS = [
    pytest.param({"type": "thinking", "thinking": "", "signature": "CAQSuREKEAgSGAI4AUII"}, id="anthropic-thinking"),
    pytest.param(
        {"type": "reasoning_content", "reasoning_content": {"text": "hmm", "signature": "EtwHCoQB"}},
        id="bedrock-reasoning_content",
    ),
]


@pytest.mark.parametrize("reasoning", _REASONING_BLOCKS)
def test_llm_rewrite_drops_reasoning_blocks(reasoning: dict[str, Any]) -> None:
    class _M:
        def invoke(self, _messages):
            return SimpleNamespace(content=[reasoning, {"type": "text", "text": "*Blocked* on Legal."}])

    out = llm_rewrite_transformer.transform(
        text="orig",
        config={"_llm_rewrite_prompt": "Return fixed.", "_model": _M()},
        project_root=Path("/tmp"),
        credentials={},
    )
    assert out == "*Blocked* on Legal."


def test_llm_rewrite_keeps_newline_between_text_blocks() -> None:
    class _M:
        def invoke(self, _messages):
            return SimpleNamespace(
                content=[
                    {"type": "text", "text": "*Blocked*"},
                    {"type": "thinking", "thinking": "", "signature": "CAQS"},
                    {"type": "text", "text": "Legal has not answered."},
                ]
            )

    out = llm_rewrite_transformer.transform(
        text="orig",
        config={"_llm_rewrite_prompt": "Return fixed.", "_model": _M()},
        project_root=Path("/tmp"),
        credentials={},
    )
    assert out == "*Blocked*\nLegal has not answered."


@pytest.mark.parametrize("reasoning", _REASONING_BLOCKS)
def test_llm_rewrite_with_only_reasoning_keeps_input_text(
    reasoning: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    class _M:
        def invoke(self, _messages):
            return SimpleNamespace(content=[reasoning])

    with caplog.at_level("WARNING"):
        out = llm_rewrite_transformer.transform(
            text="orig",
            config={"_llm_rewrite_prompt": "Return fixed.", "_model": _M()},
            project_root=Path("/tmp"),
            credentials={},
        )
    assert out == "orig"
    assert "returned no text" in caplog.text


@pytest.mark.parametrize("reasoning", _REASONING_BLOCKS)
def test_run_transformers_llm_rewrite_never_forwards_reasoning(
    monkeypatch: pytest.MonkeyPatch, reasoning: dict[str, Any]
) -> None:
    class _M:
        def invoke(self, _messages):
            return SimpleNamespace(content=[reasoning, {"type": "text", "text": "OUT"}])

    monkeypatch.setattr("abt.core.compose.create_model", lambda *a, **k: _M())
    tr = _Transformer(unique_id="transformer.t.p.r", name="r", type="llm_rewrite", prompt_template="Do it.")
    prof = ProfileTarget(type="openai", model_id="gpt-4o-mini", region="")
    out = run_transformers(
        {"r": tr}, text="IN", profile=prof, project_root=Path("/tmp"), providers_dir=None, dry_run=False
    )
    assert out == "OUT"


def test_llm_guard_pass_and_block() -> None:
    cfg = {"criteria": "be safe", "on_fail": "block"}
    out = llm_guard_transformer.transform(
        text="anything", config={**cfg, "_model": _FakeJudgeModel(True)}, project_root=Path("/tmp"), credentials={}
    )
    assert out == "anything"
    with pytest.raises(TransformBlockedError, match="bad"):
        llm_guard_transformer.transform(
            text="anything",
            config={**cfg, "_model": _FakeJudgeModel(False, "bad")},
            project_root=Path("/tmp"),
            credentials={},
        )


def test_llm_guard_skip_raises_transform_skipped_not_blocked() -> None:
    with pytest.raises(TransformSkippedError):
        llm_guard_transformer.transform(
            text="anything",
            config={"criteria": "be safe", "on_fail": "skip", "_model": _FakeJudgeModel(False, "bad")},
            project_root=Path("/tmp"),
            credentials={},
        )


def test_run_transformers_llm_rewrite_via_compose(monkeypatch: pytest.MonkeyPatch) -> None:
    class _M:
        def invoke(self, _messages):
            return SimpleNamespace(content="OUT")

    monkeypatch.setattr("abt.core.compose.create_model", lambda *a, **k: _M())
    tr = _Transformer(
        unique_id="transformer.t.p.r",
        name="r",
        type="llm_rewrite",
        prompt_template="Do it.",
        temperature=0.1,
    )
    prof = ProfileTarget(type="openai", model_id="gpt-4o-mini", region="")
    out = run_transformers(
        {"r": tr},
        text="IN",
        profile=prof,
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=False,
    )
    assert out == "OUT"


class _FakeJudgeModel:
    """Chat model stand-in whose structured output is one fixed verdict."""

    def __init__(self, passed: bool, reason: str = "") -> None:
        self.verdicts = Verdicts(verdicts=[Verdict(reason=reason, passed=passed)])

    def with_structured_output(self, _schema: Any) -> Any:
        return SimpleNamespace(invoke=lambda _messages: self.verdicts)


class _BrokenJudgeModel:
    def __init__(self, invoke: Any) -> None:
        self._invoke = invoke

    def with_structured_output(self, _schema: Any) -> Any:
        return SimpleNamespace(invoke=self._invoke)


def _raise(_messages: Any) -> Any:
    raise RuntimeError("throttled")


@pytest.mark.parametrize("on_fail", ["warn", "skip", "block"])
def test_llm_guard_judge_failure_follows_on_fail(on_fail: str) -> None:
    """A failing judge call is a failed verdict, so ``on_fail`` decides, instead of crashing the workflow."""
    config = {"criteria": "be safe", "on_fail": on_fail, "_model": _BrokenJudgeModel(_raise)}
    expected = {"warn": None, "skip": TransformSkippedError, "block": TransformBlockedError}[on_fail]
    if expected is None:
        assert (
            llm_guard_transformer.transform(text="t", config=config, project_root=Path("/tmp"), credentials={}) == "t"
        )
    else:
        with pytest.raises(expected, match="throttled"):
            llm_guard_transformer.transform(text="t", config=config, project_root=Path("/tmp"), credentials={})


def test_llm_guard_judge_timeout_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()
    monkeypatch.setattr("abt.evaluation.judge.JUDGE_TIMEOUT_SECONDS", 0.05)
    model = _BrokenJudgeModel(lambda _m: release.wait(5))
    try:
        with pytest.raises(TransformBlockedError, match="timed out"):
            llm_guard_transformer.transform(
                text="t", config={"criteria": "be safe", "_model": model}, project_root=Path("/tmp"), credentials={}
            )
    finally:
        release.set()


def test_llm_guard_model_without_structured_output_blocks() -> None:
    class _NoTools:
        def with_structured_output(self, _schema: Any) -> Any:
            raise NotImplementedError("tool calling not supported")

    with pytest.raises(TransformBlockedError, match="not supported"):
        llm_guard_transformer.transform(
            text="t", config={"criteria": "be safe", "_model": _NoTools()}, project_root=Path("/tmp"), credentials={}
        )
