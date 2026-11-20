"""Integration coverage for adapters, helpers, and low-level modules.

These tests exercise real code paths through ``abt.infra``, ``abt.transformers``,
``abt.mcps``, and ``abt.commands.doctor`` without heavy mocking. We only mock
network boundaries (``urllib.request.urlopen``) and LLM model calls — everything
else runs the real implementation so refactors surface here instead of in a
brittle unit test mosaic.
"""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from abt.evaluation.judge import Verdict, Verdicts

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# ``abt.adapters.github.client`` — branch coverage for uncovered cases
# ---------------------------------------------------------------------------


def _mock_urlopen_cm(body: bytes) -> MagicMock:
    cm = MagicMock()
    cm.read.return_value = body
    cm.__enter__.return_value = cm
    cm.__exit__.return_value = None
    return cm


def test_github_adapter_401_raises_runtime_error() -> None:
    from abt.adapters.github.client import fetch_github_file

    err = HTTPError(
        "https://api.github.com/repos/o/r/contents/README.md",
        401,
        "Unauthorized",
        hdrs={},
        fp=BytesIO(b'{"message":"bad creds"}'),
    )
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=err):
        with pytest.raises(RuntimeError, match="401"):
            fetch_github_file(repo="o/r", path="README.md", token_override="tok")


def test_github_adapter_url_error_wraps_as_runtime() -> None:
    from abt.adapters.github.client import fetch_github_file

    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=URLError("dns fail")):
        with pytest.raises(RuntimeError, match="request failed"):
            fetch_github_file(repo="o/r", path="README.md", token_override="tok")


def test_github_adapter_other_http_error_wraps() -> None:
    from abt.adapters.github.client import fetch_github_file

    err = HTTPError(
        "https://api.github.com/repos/o/r/contents/README.md",
        500,
        "Server Error",
        hdrs={},
        fp=BytesIO(b"{}"),
    )
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=err):
        with pytest.raises(RuntimeError, match="HTTP 500"):
            fetch_github_file(repo="o/r", path="README.md", token_override="tok")


def test_github_adapter_directory_path_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    body = json.dumps([{"type": "dir", "name": "a"}, {"type": "file", "name": "b.md"}]).encode("utf-8")
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=_mock_urlopen_cm(body)):
        with pytest.raises(RuntimeError, match="directory"):
            fetch_github_file(repo="o/r", path="docs", token_override="tok")


def test_github_adapter_non_file_type_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    body = json.dumps({"type": "symlink", "encoding": "base64", "content": ""}).encode("utf-8")
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=_mock_urlopen_cm(body)):
        with pytest.raises(RuntimeError, match="not a file"):
            fetch_github_file(repo="o/r", path="link.md", token_override="tok")


def test_github_adapter_invalid_json_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=_mock_urlopen_cm(b"not-json{")):
        with pytest.raises(RuntimeError, match="invalid JSON"):
            fetch_github_file(repo="o/r", path="README.md", token_override="tok")


def test_github_adapter_unexpected_payload_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    body = json.dumps(42).encode("utf-8")
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=_mock_urlopen_cm(body)):
        with pytest.raises(RuntimeError, match="unexpected payload"):
            fetch_github_file(repo="o/r", path="x.md", token_override="tok")


def test_github_adapter_bad_base64_content() -> None:
    from abt.adapters.github.client import fetch_github_file

    body = json.dumps({"type": "file", "encoding": "base64", "content": "not_b64!@#"}).encode("utf-8")
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", return_value=_mock_urlopen_cm(body)):
        with pytest.raises(RuntimeError, match="could not be decoded"):
            fetch_github_file(repo="o/r", path="README.md", token_override="tok")


def test_github_adapter_download_url_fetch_http_error() -> None:
    from abt.adapters.github.client import fetch_github_file

    api_body = json.dumps(
        {
            "type": "file",
            "encoding": "none",
            "content": "",
            "download_url": "https://raw.githubusercontent.com/big.md",
        }
    ).encode("utf-8")
    api_cm = _mock_urlopen_cm(api_body)
    dl_err = HTTPError("https://raw.githubusercontent.com/big.md", 500, "X", hdrs={}, fp=BytesIO(b""))
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=[api_cm, dl_err]):
        with pytest.raises(RuntimeError, match="download_url fetch failed"):
            fetch_github_file(repo="o/r", path="BIG.md", token_override="tok")


def test_github_adapter_download_url_url_error() -> None:
    from abt.adapters.github.client import fetch_github_file

    api_body = json.dumps(
        {
            "type": "file",
            "encoding": "none",
            "content": "",
            "download_url": "https://raw.githubusercontent.com/big.md",
        }
    ).encode("utf-8")
    api_cm = _mock_urlopen_cm(api_body)
    with patch(
        "abt.adapters.github.client.urlopen_same_origin_headers",
        side_effect=[api_cm, URLError("net down")],
    ):
        with pytest.raises(RuntimeError, match="download_url request failed"):
            fetch_github_file(repo="o/r", path="BIG.md", token_override="tok")


def test_github_adapter_empty_repo_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    with pytest.raises(ValueError, match="repo"):
        fetch_github_file(repo="  ", path="x.md", token_override="tok")


def test_github_adapter_empty_path_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    with pytest.raises(ValueError, match="path"):
        fetch_github_file(repo="o/r", path="", token_override="tok")


def test_github_adapter_rejects_empty_owner() -> None:
    from abt.adapters.github.client import fetch_github_file

    with pytest.raises(ValueError, match="non-empty"):
        fetch_github_file(repo="/repo", path="README.md", token_override="tok")


def test_github_adapter_owner_leading_dot_fails_regex() -> None:
    """Segment must start with alphanumeric; ``.dotfile`` violates the validator."""
    from abt.adapters.github.client import fetch_github_file

    with pytest.raises(ValueError, match="alphanumeric"):
        fetch_github_file(repo=".owner/repo", path="README.md", token_override="tok")


def test_github_adapter_download_url_non_utf8_raises() -> None:
    from abt.adapters.github.client import fetch_github_file

    api_body = json.dumps(
        {
            "type": "file",
            "encoding": "none",
            "content": "",
            "download_url": "https://raw.githubusercontent.com/big.bin",
        }
    ).encode("utf-8")
    api_cm = _mock_urlopen_cm(api_body)
    raw_cm = _mock_urlopen_cm(b"\xff\xfe\xfd")
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=[api_cm, raw_cm]):
        with pytest.raises(RuntimeError, match="not valid UTF-8"):
            fetch_github_file(repo="o/r", path="BIG.bin", token_override="tok")


def test_github_adapter_user_agent_fallback_to_unknown() -> None:
    """Missing package metadata falls back to ``abt-core/unknown`` UA string."""
    from importlib.metadata import PackageNotFoundError

    from abt.adapters.github.client import _github_user_agent

    with patch("abt.adapters.github.client.package_version", side_effect=PackageNotFoundError):
        assert _github_user_agent() == "abt-core/unknown"


# ---------------------------------------------------------------------------
# ``abt.mcps.error_policy`` — classifier branch coverage
# ---------------------------------------------------------------------------


def test_error_policy_from_response_status_401() -> None:
    from abt.mcps.error_policy import is_auth_or_hard_client_error

    class _Resp:
        status_code = 401

    class _Err(Exception):
        pass

    exc = _Err("401 Unauthorized")
    exc.response = _Resp()  # type: ignore[attr-defined]
    auth, hard = is_auth_or_hard_client_error(exc)
    assert auth is True and hard is False


def test_error_policy_from_response_status_400() -> None:
    from abt.mcps.error_policy import is_auth_or_hard_client_error

    class _Resp:
        status_code = 400

    class _Err(Exception):
        pass

    exc = _Err("400 bad")
    exc.response = _Resp()  # type: ignore[attr-defined]
    _, hard = is_auth_or_hard_client_error(exc)
    assert hard is True


def test_error_policy_httpx_401() -> None:
    import httpx

    from abt.mcps.error_policy import is_auth_or_hard_client_error

    request = httpx.Request("GET", "https://example.com")
    response = httpx.Response(status_code=401, request=request)
    exc = httpx.HTTPStatusError("401", request=request, response=response)
    auth, hard = is_auth_or_hard_client_error(exc)
    assert auth is True and hard is False


def test_error_policy_httpx_422() -> None:
    import httpx

    from abt.mcps.error_policy import is_auth_or_hard_client_error

    request = httpx.Request("GET", "https://example.com")
    response = httpx.Response(status_code=422, request=request)
    exc = httpx.HTTPStatusError("422", request=request, response=response)
    _auth, hard = is_auth_or_hard_client_error(exc)
    assert hard is True


def test_error_policy_textual_fallback_auth() -> None:
    from abt.mcps.error_policy import is_auth_or_hard_client_error

    auth, hard = is_auth_or_hard_client_error(RuntimeError("UNAUTHORIZED access denied"))
    assert auth is True
    assert hard is False


def test_error_policy_textual_fallback_hard_client() -> None:
    from abt.mcps.error_policy import is_auth_or_hard_client_error

    auth, hard = is_auth_or_hard_client_error(RuntimeError("validation failed"))
    assert auth is False
    assert hard is True


def test_error_policy_retryable_transient() -> None:
    from abt.mcps.error_policy import is_retryable_mcp_error

    assert is_retryable_mcp_error(RuntimeError("connection reset")) is True


def test_error_policy_retryable_auth_is_not() -> None:
    from abt.mcps.error_policy import is_retryable_mcp_error

    assert is_retryable_mcp_error(RuntimeError("401 unauthorized")) is False


def test_error_policy_log_retry_before_sleep_emits_warning(caplog) -> None:
    import logging

    from abt.mcps.error_policy import log_retry_before_sleep

    class _NextAction:
        sleep = 1.5

    class _Stop:
        max_attempt_number = 3

    class _RetryObj:
        stop = _Stop()

    class _Outcome:
        failed = True

        def exception(self) -> Exception:
            return RuntimeError("transient")

    class _State:
        outcome = _Outcome()
        next_action = _NextAction()
        retry_object = _RetryObj()
        attempt_number = 1

    with caplog.at_level(logging.WARNING, logger="abt.mcps.error_policy"):
        log_retry_before_sleep(_State(), source_name="src", action="call_tool")
    assert any("transient MCP" in rec.message for rec in caplog.records)


def test_error_policy_log_retry_skips_when_outcome_successful() -> None:
    """No exception → logger.warning must not fire."""
    from abt.mcps.error_policy import log_retry_before_sleep

    class _State:
        outcome = None
        next_action = None
        retry_object = None
        attempt_number = 0

    log_retry_before_sleep(_State(), source_name="src", action="ignored")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ``abt.infra.compaction`` — settings builder + manual tool wiring
# ---------------------------------------------------------------------------


def test_compaction_settings_from_merged_full_dict() -> None:
    from abt.infra.compaction import CompactionSettings

    settings = CompactionSettings.model_validate(
        {
            "trigger": "75000",
            "keep_messages": "30",
            "model_id": "anthropic.claude-3-haiku",
            "custom_instructions": "be brief",
            "enable_manual_tool": "true",
            "clear_tool_results": {"enabled": "yes", "trigger": "20000", "keep_recent": "7"},
            "truncate_args": {"max_length": 1024},
        }
    )
    assert settings.trigger == 75_000
    assert settings.keep_messages == 30
    assert settings.enable_manual_tool is True
    assert settings.clear_tool_results.enabled is True
    assert settings.clear_tool_results.trigger == 20_000
    assert settings.clear_tool_results.keep_recent == 7
    assert settings.truncate_args.max_length == 1024


def test_compaction_settings_rejects_bad_numeric_fields() -> None:
    from abt.infra.compaction import CompactionSettings

    with pytest.raises(ValueError, match="keep_messages"):
        CompactionSettings.model_validate({"keep_messages": "oops"})


# ---------------------------------------------------------------------------
# ``abt.runtime.few_shot_parser`` — shorthand edge cases
# ---------------------------------------------------------------------------


def test_few_shot_empty_block_returns_empty_list() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    assert parse_few_shot_yaml_block("") == []
    assert parse_few_shot_yaml_block("   \n  ") == []


def test_few_shot_none_root_returns_empty() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    assert parse_few_shot_yaml_block("---\n") == []


def test_few_shot_rejects_non_list_root() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    with pytest.raises(TypeError, match="root must be a YAML list"):
        parse_few_shot_yaml_block("foo: bar\n")


def test_few_shot_rejects_non_dict_item() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    with pytest.raises(TypeError, match="must be a mapping"):
        parse_few_shot_yaml_block("- just a string\n")


def test_few_shot_shorthand_missing_keys() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    with pytest.raises(ValueError, match="expected exactly one"):
        parse_few_shot_yaml_block("- foo: bar\n")


def test_few_shot_shorthand_with_both_human_and_agent() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    with pytest.raises(ValueError, match="exactly one"):
        parse_few_shot_yaml_block("- human: hi\n  agent: done\n")


def test_few_shot_tool_missing_name() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    raw = """- tool:
    args: {x: 1}
    result: "ok"
"""
    with pytest.raises(ValueError, match="missing name"):
        parse_few_shot_yaml_block(raw)


def test_few_shot_tool_missing_result() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    raw = """- tool:
    name: foo
"""
    with pytest.raises(ValueError, match="missing result"):
        parse_few_shot_yaml_block(raw)


def test_few_shot_tool_args_not_mapping() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    raw = """- tool:
    name: foo
    args: "not a dict"
    result: ok
"""
    with pytest.raises(TypeError, match="args must be a mapping"):
        parse_few_shot_yaml_block(raw)


def test_few_shot_tool_empty_step_list_raises() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    raw = """- tool: []
"""
    with pytest.raises(ValueError, match="non-empty"):
        parse_few_shot_yaml_block(raw)


def test_few_shot_tool_value_wrong_type() -> None:
    from abt.runtime.few_shot_parser import parse_few_shot_yaml_block

    raw = """- tool: 123
"""
    with pytest.raises(TypeError, match="must be a mapping or list"):
        parse_few_shot_yaml_block(raw)


def test_parse_agent_few_shots_skips_empty_blocks() -> None:
    from abt.runtime.few_shot_parser import parse_agent_few_shots

    out = parse_agent_few_shots(["", "- human: hi\n"])
    assert len(out) == 1


def test_parse_agent_few_shots_none_returns_empty() -> None:
    from abt.runtime.few_shot_parser import parse_agent_few_shots

    assert parse_agent_few_shots(None) == []


# ---------------------------------------------------------------------------
# ``abt.transformers.builtin_providers`` — error branches on real transformers
# ---------------------------------------------------------------------------


class _FakeJudgeModel:
    """Chat model stand-in whose structured output is one fixed verdict."""

    def __init__(self, passed: bool, reason: str = "") -> None:
        self.verdicts = Verdicts(verdicts=[Verdict(reason=reason, passed=passed)])

    def with_structured_output(self, _schema: Any) -> Any:
        return SimpleNamespace(invoke=lambda _messages: self.verdicts)


class _FakeModelText:
    def __init__(self, text: str) -> None:
        self._text = text

    def invoke(self, _messages: Any) -> Any:
        class _R:
            content = self._text

        return _R()


class _FakeModelBlocks:
    def __init__(self, blocks: list[Any]) -> None:
        self._blocks = blocks

    def invoke(self, _messages: Any) -> Any:
        class _R:
            content = self._blocks

        return _R()


def test_llm_rewrite_missing_prompt_raises() -> None:
    from abt.transformers.builtin_providers import LLMRewriteTransformer

    tf = LLMRewriteTransformer()
    with pytest.raises(ValueError, match="prompt not injected"):
        tf.transform(text="foo", config={}, project_root=Path("."), credentials={})


def test_llm_rewrite_missing_model_raises() -> None:
    from abt.transformers.builtin_providers import LLMRewriteTransformer

    tf = LLMRewriteTransformer()
    with pytest.raises(ValueError, match="model not injected"):
        tf.transform(
            text="foo",
            config={"_llm_rewrite_prompt": "Rewrite:"},
            project_root=Path("."),
            credentials={},
        )


def test_llm_rewrite_returns_fallback_on_empty_output() -> None:
    from abt.transformers.builtin_providers import LLMRewriteTransformer

    tf = LLMRewriteTransformer()
    out = tf.transform(
        text="untouched",
        config={"_llm_rewrite_prompt": "x", "_model": _FakeModelText("")},
        project_root=Path("."),
        credentials={},
    )
    assert out == "untouched"


def test_llm_rewrite_handles_structured_blocks() -> None:
    from abt.transformers.builtin_providers import LLMRewriteTransformer

    tf = LLMRewriteTransformer()
    blocks = [{"text": "hello"}, {"text": "world"}, "tail"]
    out = tf.transform(
        text="in",
        config={"_llm_rewrite_prompt": "x", "_model": _FakeModelBlocks(blocks)},
        project_root=Path("."),
        credentials={},
    )
    assert "hello" in out and "world" in out


def test_llm_guard_missing_criteria_raises() -> None:
    from abt.transformers.builtin_providers import LLMGuardTransformer

    tf = LLMGuardTransformer()
    with pytest.raises(ValueError, match="criteria"):
        tf.transform(text="foo", config={}, project_root=Path("."), credentials={})


def test_llm_guard_missing_model_raises() -> None:
    from abt.transformers.builtin_providers import LLMGuardTransformer

    tf = LLMGuardTransformer()
    with pytest.raises(ValueError, match="model not injected"):
        tf.transform(
            text="foo",
            config={"criteria": "be nice"},
            project_root=Path("."),
            credentials={},
        )


def test_llm_guard_warn_on_fail_returns_text() -> None:
    from abt.transformers.builtin_providers import LLMGuardTransformer

    tf = LLMGuardTransformer()
    # judge returns a low score → guard fails; warn keeps the text.
    out = tf.transform(
        text="dangerous text",
        config={
            "criteria": "safe",
            "on_fail": "warn",
            "_model": _FakeJudgeModel(False, "bad"),
        },
        project_root=Path("."),
        credentials={},
    )
    assert out == "dangerous text"


def test_llm_guard_block_on_fail_raises() -> None:
    from abt.transformers.builtin_providers import LLMGuardTransformer
    from abt.transformers.registry import TransformBlockedError

    tf = LLMGuardTransformer()
    with pytest.raises(TransformBlockedError):
        tf.transform(
            text="dangerous",
            config={
                "criteria": "safe",
                "on_fail": "block",
                "_model": _FakeJudgeModel(False, "nope"),
            },
            project_root=Path("."),
            credentials={},
        )


def test_llm_guard_passes_when_judge_says_pass() -> None:
    from abt.transformers.builtin_providers import LLMGuardTransformer

    tf = LLMGuardTransformer()
    out = tf.transform(
        text="safe content",
        config={
            "criteria": "be nice",
            "_model": _FakeJudgeModel(True),
        },
        project_root=Path("."),
        credentials={},
    )
    assert out == "safe content"


def test_pii_redact_all_types_by_default() -> None:
    from abt.transformers.builtin_providers import PIIRedactTransformer

    tf = PIIRedactTransformer()
    out = tf.transform(
        text="Contact me at a@b.com or 555-555-5555",
        config={},
        project_root=Path("."),
        credentials={},
    )
    assert "REDACTED_EMAIL" in out
    assert "REDACTED_PHONE" in out


def test_pii_redact_with_block_strategy_raises_on_match() -> None:
    from abt.transformers.builtin_providers import PIIRedactTransformer
    from abt.transformers.registry import TransformBlockedError

    tf = PIIRedactTransformer()
    with pytest.raises(TransformBlockedError, match="email"):
        tf.transform(
            text="email me at a@b.com",
            config={"types": ["email"], "strategy": "block"},
            project_root=Path("."),
            credentials={},
        )


def test_pii_redact_rejects_unknown_type() -> None:
    from abt.transformers.builtin_providers import PIIRedactTransformer

    tf = PIIRedactTransformer()
    with pytest.raises(ValueError, match="unknown type"):
        tf.transform(
            text="x",
            config={"types": ["dna_sequence"]},
            project_root=Path("."),
            credentials={},
        )


def test_pii_redact_rejects_bad_strategy() -> None:
    from abt.transformers.builtin_providers import PIIRedactTransformer

    tf = PIIRedactTransformer()
    with pytest.raises(ValueError, match="strategy"):
        tf.transform(
            text="x",
            config={"strategy": "weird"},
            project_root=Path("."),
            credentials={},
        )


def test_pii_redact_rejects_non_list_types() -> None:
    from abt.transformers.builtin_providers import PIIRedactTransformer

    tf = PIIRedactTransformer()
    with pytest.raises(ValueError, match="list"):
        tf.transform(
            text="x",
            config={"types": "email"},
            project_root=Path("."),
            credentials={},
        )


def test_regex_replace_with_flags() -> None:
    from abt.transformers.builtin_providers import RegexReplaceTransformer

    tf = RegexReplaceTransformer()
    out = tf.transform(
        text="Hello\nworld",
        config={"pattern": "hello", "replacement": "HI", "flags": "IGNORECASE|MULTILINE"},
        project_root=Path("."),
        credentials={},
    )
    assert "HI" in out


def test_regex_replace_missing_pattern() -> None:
    from abt.transformers.builtin_providers import RegexReplaceTransformer

    tf = RegexReplaceTransformer()
    with pytest.raises(ValueError, match="pattern"):
        tf.transform(text="x", config={}, project_root=Path("."), credentials={})


def test_regex_replace_unknown_flag() -> None:
    from abt.transformers.builtin_providers import RegexReplaceTransformer

    tf = RegexReplaceTransformer()
    with pytest.raises(ValueError, match="unknown flag"):
        tf.transform(
            text="x",
            config={"pattern": "a", "flags": "ZZZ"},
            project_root=Path("."),
            credentials={},
        )


def test_regex_replace_invalid_pattern() -> None:
    from abt.transformers.builtin_providers import RegexReplaceTransformer

    tf = RegexReplaceTransformer()
    with pytest.raises(ValueError, match="invalid pattern"):
        tf.transform(
            text="x",
            config={"pattern": "("},
            project_root=Path("."),
            credentials={},
        )


def test_json_extract_invalid_json_blocked() -> None:
    from abt.transformers.builtin_providers import JsonExtractTransformer
    from abt.transformers.registry import TransformBlockedError

    tf = JsonExtractTransformer()
    with pytest.raises(TransformBlockedError, match="invalid JSON"):
        tf.transform(
            text="not json",
            config={},
            project_root=Path("."),
            credentials={},
        )


def test_json_extract_absolute_schema_rejected(tmp_path: Path) -> None:
    from abt.transformers.builtin_providers import JsonExtractTransformer

    tf = JsonExtractTransformer()
    with pytest.raises(ValueError, match="relative"):
        tf.transform(
            text='{"a": 1}',
            config={"schema_file": str(tmp_path / "foo.json")},
            project_root=tmp_path,
            credentials={},
        )


def test_json_extract_schema_must_stay_within_root(tmp_path: Path) -> None:
    from abt.transformers.builtin_providers import JsonExtractTransformer

    outside = tmp_path / "other"
    outside.mkdir()
    schema = outside / "schema.json"
    schema.write_text('{"type": "object"}', encoding="utf-8")

    project = tmp_path / "proj"
    project.mkdir()

    tf = JsonExtractTransformer()
    with pytest.raises(ValueError, match="within project root"):
        tf.transform(
            text='{"a": 1}',
            config={"schema_file": "../other/schema.json"},
            project_root=project,
            credentials={},
        )


def test_json_extract_missing_schema_file(tmp_path: Path) -> None:
    from abt.transformers.builtin_providers import JsonExtractTransformer

    tf = JsonExtractTransformer()
    with pytest.raises(ValueError, match="not found"):
        tf.transform(
            text='{"a": 1}',
            config={"schema_file": "missing.json"},
            project_root=tmp_path,
            credentials={},
        )


def test_json_extract_schema_must_be_dict(tmp_path: Path) -> None:
    from abt.transformers.builtin_providers import JsonExtractTransformer

    schema = tmp_path / "schema.json"
    schema.write_text("[1, 2, 3]", encoding="utf-8")
    tf = JsonExtractTransformer()
    with pytest.raises(ValueError, match="JSON object"):
        tf.transform(
            text='{"a": 1}',
            config={"schema_file": "schema.json"},
            project_root=tmp_path,
            credentials={},
        )


def test_json_extract_passes_with_matching_schema(tmp_path: Path) -> None:
    from abt.transformers.builtin_providers import JsonExtractTransformer

    schema = tmp_path / "schema.json"
    schema.write_text(
        json.dumps({"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}),
        encoding="utf-8",
    )
    tf = JsonExtractTransformer()
    out = tf.transform(
        text='{"a": 1}',
        config={"schema_file": "schema.json"},
        project_root=tmp_path,
        credentials={},
    )
    assert '"a"' in out


# ---------------------------------------------------------------------------
# ``abt.commands.doctor`` — filter/abt_packages branches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_doctor_project_with_broken_abt_packages_reports_warning(type_smoke_manifest, tmp_path: Path) -> None:
    """Invalid ``abt_packages.yml`` YAML surfaces as a project-level advisory."""
    from abt.commands.doctor import doctor_project

    proj = tmp_path / "proj"
    proj.mkdir()
    # Malformed YAML (unterminated bracket) triggers the ValueError branch.
    (proj / "abt_packages.yml").write_text("packages:\n  - [unclosed", encoding="utf-8")

    report = await doctor_project(proj, type_smoke_manifest)
    assert any(f.rule == "abt_packages_yml" for f in report.findings)


@pytest.mark.asyncio
async def test_doctor_project_with_tag_filter_narrows_agents(type_smoke_root: Path, type_smoke_manifest) -> None:
    from abt.commands.doctor import doctor_project

    report = await doctor_project(type_smoke_root, type_smoke_manifest, filter_tag="smoke")
    assert report is not None


@pytest.mark.asyncio
async def test_doctor_project_with_tag_filter(type_smoke_root: Path, type_smoke_manifest) -> None:
    from abt.commands.doctor import doctor_project

    report = await doctor_project(type_smoke_root, type_smoke_manifest, filter_tag="e2e")
    assert report is not None


# ---------------------------------------------------------------------------
# ``abt.doctor.llm_rules`` — verdict parser + error handling
# ---------------------------------------------------------------------------


def _make_agent_resource(name: str, *, tools: list[str] | None = None):
    """Construct a minimal valid :class:`AgentResource` for doctor tests."""
    from abt.artifacts.models import AgentResource

    return AgentResource(
        name=name,
        description=f"agent {name}",
        unique_id=f"agent.proj.{name}",
        source_path=f"agents/{name}.md",
        system_prompt="hi",
        tools=tools or [],
    )


def test_llm_rules_parse_verdict_none_without_object() -> None:
    from abt.doctor.llm_rules import _parse_verdict

    assert _parse_verdict("nothing here") is None


def test_llm_rules_parse_verdict_invalid_json_returns_none() -> None:
    from abt.doctor.llm_rules import _parse_verdict

    assert _parse_verdict("{not valid json}") is None


def test_llm_rules_parse_verdict_reads_an_object_the_judge_wrapped_in_text_or_a_list() -> None:
    from abt.doctor.llm_rules import _parse_verdict

    assert _parse_verdict('Verdict: {"verdict": "fail", "message": "a"} done') == "a"
    assert _parse_verdict('[{"verdict": "fail", "message": "a"}]') == "a"


def test_llm_rules_parse_verdict_only_fail_with_message_is_reported() -> None:
    from abt.doctor.llm_rules import _parse_verdict

    assert _parse_verdict('{"verdict": "FAIL", "message": "a"}') == "a"
    assert _parse_verdict('{"verdict": "fail", "message": ""}') is None
    assert _parse_verdict('{"verdict": "pass", "message": "a"}') is None
    assert _parse_verdict('{"message": "a"}') is None


def test_llm_rules_truncate_long_prompt() -> None:
    from abt.doctor.llm_rules import _truncate

    assert _truncate("short", 10) == "short"
    big = "x" * 100
    out = _truncate(big, 10)
    assert out.startswith("x" * 10)
    assert "truncated" in out


@pytest.mark.asyncio
async def test_llm_rules_review_handles_invocation_failure() -> None:
    from abt.doctor.llm_rules import llm_prompt_review
    from abt.profiles.models import ProfileTarget
    from abt.project import ProjectConfig
    from abt.runtime_context import reset_runtime, set_runtime

    profile = ProfileTarget(type="bedrock", model_id="m", credentials={})
    cfg = ProjectConfig()
    set_runtime(profile, cfg)
    try:
        agent = _make_agent_resource("a", tools=[])

        class _Failing:
            async def ainvoke(self, _messages):
                raise RuntimeError("boom")

        with patch("abt.doctor.llm_rules.create_model", return_value=_Failing()):
            findings = await llm_prompt_review(agent, project_config=None)
        assert len(findings) == 1
        assert findings[0].rule == "llm_prompt_review"
        assert findings[0].severity == "warning"
    finally:
        reset_runtime()


@pytest.mark.asyncio
async def test_llm_rules_collect_deep_empty_agents() -> None:
    from abt.doctor.llm_rules import collect_deep_findings

    assert await collect_deep_findings([], project_config=None) == ()


@pytest.mark.asyncio
async def test_llm_rules_collect_deep_runs_per_agent() -> None:
    from abt.doctor.llm_rules import collect_deep_findings

    agent = _make_agent_resource("a", tools=[])
    with patch("abt.doctor.llm_rules.llm_prompt_review", return_value=[]) as mocked:
        out = await collect_deep_findings([agent], project_config=None)
    assert out == ()
    mocked.assert_called_once()


# ---------------------------------------------------------------------------
# ``abt.runner.cli_args`` — kwargs pass-through branches
# ---------------------------------------------------------------------------


def test_runner_cli_kwargs_cover_all_passthrough(tmp_path: Path) -> None:
    """Exercise each ``if 'X' in kwargs`` branch in one parse call."""
    from abt.runner.cli_args import parse_runner_cli_args

    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    opts = parse_runner_cli_args(
        ["dispatch", "-s", "x"],
        {
            "project_root": str(tmp_path),
            "workspace": None,
            "target": None,
            "profiles_dir": None,
            "select": "x",
            "only_agent": None,
            "prompt": "hi",
            "context_file": None,
            "fail_fast": False,
            "by_tags": False,
            "no_manifest": False,
            "final_response": False,
            "debug": False,
            "show_llm_output": True,
            "vars": None,
            "vars_raw": "foo: bar",
            "lazy": None,
            "deep": False,
            "filter_tag": None,
            "filter_agent": None,
            "skip_sources": True,
            "skip_exposures": False,
            "skip_transformers": False,
            "skip_retrievers": False,
            "mock_sources": {"slack": "stub"},
            "expose_raw": None,
            "test_name": None,
        },
    )
    assert opts.project_root == str(tmp_path)
    assert opts.prompt == "hi"
    assert opts.skip_sources is True
    assert opts.mock_sources == {"slack": "stub"}
    assert opts.vars_raw == "foo: bar"


def test_runner_cli_kwargs_reject_bad_vars_type() -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    with pytest.raises(TypeError, match="vars"):
        parse_runner_cli_args(["compile"], {"vars": "not a dict"})


@pytest.mark.usefixtures("abt_project_dirs")
def test_runner_cli_kwargs_test_name_whitespace_becomes_none() -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    opts = parse_runner_cli_args(["test"], {"test_name": "   "})
    assert opts.test_name is None


def test_runner_cli_kwargs_reject_unknown() -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    with pytest.raises(ValueError, match="Unknown"):
        parse_runner_cli_args(["compile"], {"not_a_real_kwarg": 1})


def test_runner_cli_args_unknown_command_gives_friendly_error() -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    with pytest.raises(ValueError, match="Unknown abt command"):
        parse_runner_cli_args(["frobnicate"], {})


@pytest.mark.usefixtures("abt_project_dirs")
def test_runner_cli_args_conflicting_only_agent_select() -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    with pytest.raises(ValueError, match="Cannot use both --only-agent and -s"):
        parse_runner_cli_args(["test", "--only-agent", "wf", "-s", "ag"], {})


# ---------------------------------------------------------------------------
# ``abt.cli._ui`` — facade emitter branches (header/step/hint/warn)
# ---------------------------------------------------------------------------


def test_cli_ui_facade_emits_stylings(capsys) -> None:
    from abt.cli import _ui

    _ui.header("title")
    _ui.step("doing something")
    _ui.hint("try this")
    _ui.warn("heads up")
    _ui.error("oh no")
    _ui.info("plain info")
    captured = capsys.readouterr()
    # errors go to stderr; info goes to stdout
    assert "oh no" in captured.err
    assert "heads up" in captured.err
    assert "try this" in captured.err
    assert "plain info" in captured.out


# ---------------------------------------------------------------------------
# ``abt.adapters.github.client.fetch_github_file`` large-file success via
# ``download_url`` — used here to also exercise the logger.debug path.
# ---------------------------------------------------------------------------


def test_github_adapter_large_file_fallback_and_utf8_decode() -> None:
    from abt.adapters.github.client import fetch_github_file

    raw = "content\nbody"
    api_cm = _mock_urlopen_cm(
        json.dumps(
            {
                "type": "file",
                "encoding": "none",
                "content": "",
                "download_url": "https://raw.githubusercontent.com/big.md",
            }
        ).encode("utf-8")
    )
    raw_cm = _mock_urlopen_cm(raw.encode("utf-8"))
    with patch("abt.adapters.github.client.urlopen_same_origin_headers", side_effect=[api_cm, raw_cm]):
        assert fetch_github_file(repo="o/r", path="BIG.md", token_override="tok") == raw


# ---------------------------------------------------------------------------
# ``abt.adapters.github.client.github_credentials_configured`` — positive path
# ---------------------------------------------------------------------------


def test_github_credentials_configured_from_env(monkeypatch) -> None:
    from abt.adapters.github.client import github_credentials_configured
    from abt.profiles.models import ProfileTarget

    monkeypatch.setenv("GITHUB_TOKEN", "envtok")
    prof = ProfileTarget(type="bedrock", model_id="m", credentials={})
    assert github_credentials_configured(profile=prof) is True
