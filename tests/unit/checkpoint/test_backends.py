"""Unit tests for each built-in checkpoint backend."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ── Memory backend ────────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_memory_backend_yields_memory_saver(tmp_path: Path):
    from langgraph.checkpoint.memory import MemorySaver

    from abt.checkpoint.backends.memory import memory_backend

    async with memory_backend.build(spec_config={}, workspace_dir=tmp_path) as saver:
        assert isinstance(saver, MemorySaver)


@pytest.mark.anyio
async def test_memory_backend_extra_configurable_is_empty(tmp_path: Path):
    from abt.checkpoint.backends.memory import memory_backend

    assert memory_backend.extra_configurable({}) == {}


# ── SQLite backend ────────────────────────────────────────────────────────────


def _make_fake_sqlite_module(opened_path: list[str] | None = None):
    """Return a mock ``langgraph.checkpoint.sqlite.aio`` module with a fake ``AsyncSqliteSaver``."""

    class _FakeSaver:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    class _FakeAsyncSqliteSaver:
        @staticmethod
        def from_conn_string(path_str: str) -> _FakeSaver:
            if opened_path is not None:
                opened_path.append(path_str)
            return _FakeSaver()

    fake_mod = MagicMock()
    fake_mod.AsyncSqliteSaver = _FakeAsyncSqliteSaver
    return fake_mod


@pytest.mark.anyio
async def test_sqlite_backend_default_path_under_workspace(tmp_path: Path):
    from abt.checkpoint.backends.sqlite import _DEFAULT_RELATIVE_PATH, SqliteBackend

    opened_path: list[str] = []
    fake_mod = _make_fake_sqlite_module(opened_path)

    with patch.dict("sys.modules", {"langgraph.checkpoint.sqlite.aio": fake_mod}):
        backend = SqliteBackend()
        async with backend.build(spec_config={}, workspace_dir=tmp_path):
            pass

    expected = str((tmp_path / _DEFAULT_RELATIVE_PATH).resolve())
    assert opened_path[0] == expected


@pytest.mark.anyio
async def test_sqlite_backend_custom_path_used(tmp_path: Path):
    from abt.checkpoint.backends.sqlite import SqliteBackend

    opened_path: list[str] = []
    fake_mod = _make_fake_sqlite_module(opened_path)

    custom = str(tmp_path / "custom.sqlite")
    with patch.dict("sys.modules", {"langgraph.checkpoint.sqlite.aio": fake_mod}):
        backend = SqliteBackend()
        async with backend.build(spec_config={"path": custom}, workspace_dir=tmp_path):
            pass

    assert opened_path[0] == custom


@pytest.mark.anyio
async def test_sqlite_backend_creates_parent_dirs(tmp_path: Path):
    from abt.checkpoint.backends.sqlite import SqliteBackend

    nested = str(tmp_path / "deep" / "nested" / "db.sqlite")
    fake_mod = _make_fake_sqlite_module()

    with patch.dict("sys.modules", {"langgraph.checkpoint.sqlite.aio": fake_mod}):
        backend = SqliteBackend()
        async with backend.build(spec_config={"path": nested}, workspace_dir=tmp_path):
            pass

    assert (tmp_path / "deep" / "nested").is_dir()


@pytest.mark.anyio
async def test_sqlite_backend_raises_helpful_error_on_missing_extra(tmp_path: Path):
    from abt.checkpoint.backends.sqlite import SqliteBackend

    with patch.dict("sys.modules", {"langgraph.checkpoint.sqlite.aio": None}):
        backend = SqliteBackend()
        with pytest.raises(RuntimeError, match="checkpoint-sqlite"):
            async with backend.build(spec_config={}, workspace_dir=tmp_path):
                pass


def test_sqlite_backend_extra_configurable_is_empty():
    from abt.checkpoint.backends.sqlite import sqlite_backend

    assert sqlite_backend.extra_configurable({}) == {}


# ── Bedrock AgentCore backend ─────────────────────────────────────────────────


def test_bedrock_normalize_thread_id_replaces_disallowed_chars():
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    # AgentCore sessionId regex [a-zA-Z0-9][a-zA-Z0-9-_]* — both ':' and '.' must be replaced.
    assert _normalize_thread_id("slack:C0123:1234567890.123").startswith("slack_C0123_1234567890_123_")


def test_bedrock_normalize_thread_id_replaces_dots_keeps_dashes():
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    assert _normalize_thread_id("abt-prod.session-42").startswith("abt-prod_session-42_")


def test_bedrock_normalize_thread_id_prefixes_non_alnum_first_char():
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    assert _normalize_thread_id("-leading-dash").startswith("s-leading-dash_")
    assert _normalize_thread_id("_leading_underscore").startswith("s_leading_underscore_")
    assert _normalize_thread_id(".leading-dot").startswith("s_leading-dot_")


def test_bedrock_normalize_thread_id_truncates_with_hash():
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    long_id = "a" * 200
    result = _normalize_thread_id(long_id)
    assert len(result) <= 128
    # Ends with hash suffix.
    assert "_" in result


def test_bedrock_normalize_thread_id_is_deterministic():
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    assert _normalize_thread_id("same-id") == _normalize_thread_id("same-id")


def test_bedrock_normalize_thread_id_empty_still_gets_hash_suffix():
    """No special case for empty input — matches the docstring's "always appended"."""
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    result = _normalize_thread_id("")
    assert result.startswith("s_")
    assert result == _normalize_thread_id("")


def test_bedrock_normalize_thread_id_distinct_ids_that_collapse_to_same_chars_dont_collide():
    """Regression: multi-source thread_ids are composed as `"|".join(sorted(keys))`
    (checkpoint/thread_id.py). Both `|` and `_` inside a key collapse to the same
    `_` char, so distinct key sets can produce the identical `safe` string — the
    hash suffix (derived from the original, pre-collapse string) must still tell
    them apart, or two unrelated conversations silently share one Bedrock session.
    """
    from abt.checkpoint.backends.bedrock_agentcore import _normalize_thread_id

    id_a = "|".join(sorted(["a", "b_c"]))  # "a|b_c"
    id_b = "|".join(sorted(["a_b", "c"]))  # "a_b|c"
    assert id_a != id_b
    assert _normalize_thread_id(id_a) != _normalize_thread_id(id_b)


def test_bedrock_extra_configurable_returns_actor_id():
    from abt.checkpoint.backends.bedrock_agentcore import bedrock_backend

    extras = bedrock_backend.extra_configurable({"actor_id": "abt-prod"})
    assert extras == {"actor_id": "abt-prod"}


def test_bedrock_extra_configurable_empty_when_no_actor_id():
    from abt.checkpoint.backends.bedrock_agentcore import bedrock_backend

    assert bedrock_backend.extra_configurable({}) == {}


@pytest.mark.anyio
async def test_bedrock_backend_raises_helpful_error_on_missing_extra(tmp_path: Path):
    from abt.checkpoint.backends.bedrock_agentcore import BedrockAgentCoreBackend

    backend = BedrockAgentCoreBackend()
    with patch.dict(
        "sys.modules",
        {
            "langgraph.checkpoint.aws.bedrock_agentcore": None,
            "langgraph_checkpoint_aws.bedrock_agentcore": None,
            "langgraph_checkpoint_aws": None,
        },
    ):
        with pytest.raises(RuntimeError, match="checkpoint-bedrock"):
            async with backend.build(
                spec_config={"memory_id": "mem-123", "actor_id": "abt-prod"},
                workspace_dir=tmp_path,
            ):
                pass


@pytest.mark.anyio
async def test_bedrock_backend_raises_when_memory_id_missing(tmp_path: Path):
    from abt.checkpoint.backends.bedrock_agentcore import BedrockAgentCoreBackend

    class _FakeSaver:
        pass

    fake_module = MagicMock()
    fake_module.AgentCoreMemorySaver = MagicMock(return_value=_FakeSaver())

    with patch.dict("sys.modules", {"langgraph.checkpoint.aws.bedrock_agentcore": fake_module}):
        backend = BedrockAgentCoreBackend()
        with pytest.raises(ValueError, match="memory_id"):
            async with backend.build(spec_config={}, workspace_dir=tmp_path):
                pass


# ── DynamoDB backend ──────────────────────────────────────────────────────────


def _make_fake_dynamodb_module(captured: dict | None = None):
    """Return a mock ``langgraph_checkpoint_aws`` module with a fake ``DynamoDBSaver``.

    The fake saver records its constructor kwargs into *captured* so tests can
    assert the backend forwarded config correctly without a live DynamoDB.
    """

    class _FakeSaver:
        def __init__(self, **kwargs):
            if captured is not None:
                captured.update(kwargs)

        def close(self):  # best-effort cleanup path that the backend calls
            if captured is not None:
                captured["_closed"] = True

    fake_mod = MagicMock()
    fake_mod.DynamoDBSaver = _FakeSaver
    return fake_mod


@pytest.mark.anyio
async def test_dynamodb_backend_raises_helpful_error_on_missing_extra(tmp_path: Path):
    from abt.checkpoint.backends.dynamodb import DynamoDbBackend

    with patch.dict("sys.modules", {"langgraph_checkpoint_aws": None}):
        backend = DynamoDbBackend()
        with pytest.raises(RuntimeError, match="checkpoint-dynamodb"):
            async with backend.build(
                spec_config={"table_name": "cp"},
                workspace_dir=tmp_path,
            ):
                pass


@pytest.mark.anyio
async def test_dynamodb_backend_requires_table_name(tmp_path: Path):
    from abt.checkpoint.backends.dynamodb import DynamoDbBackend

    fake_mod = _make_fake_dynamodb_module()
    with patch.dict("sys.modules", {"langgraph_checkpoint_aws": fake_mod}):
        backend = DynamoDbBackend()
        with pytest.raises(ValueError, match="table_name"):
            async with backend.build(spec_config={}, workspace_dir=tmp_path):
                pass


@pytest.mark.anyio
async def test_dynamodb_backend_forwards_config(tmp_path: Path):
    from abt.checkpoint.backends.dynamodb import DynamoDbBackend

    captured: dict = {}
    fake_mod = _make_fake_dynamodb_module(captured)
    with patch.dict("sys.modules", {"langgraph_checkpoint_aws": fake_mod}):
        backend = DynamoDbBackend()
        async with backend.build(
            spec_config={
                "table_name": "abt-checkpoints",
                "region_name": "eu-west-1",
                "endpoint_url": "http://localhost:8000",
                "ttl_seconds": 604800,
                "enable_checkpoint_compression": True,
                "s3_offload_config": {"bucket_name": "cp-overflow"},
            },
            workspace_dir=tmp_path,
        ):
            pass

    assert captured["table_name"] == "abt-checkpoints"
    assert captured["region_name"] == "eu-west-1"
    assert captured["endpoint_url"] == "http://localhost:8000"
    assert captured["ttl_seconds"] == 604800
    assert captured["enable_checkpoint_compression"] is True
    assert captured["s3_offload_config"] == {"bucket_name": "cp-overflow"}
    assert captured.get("_closed") is True, "backend must call saver.close() on exit"


@pytest.mark.anyio
async def test_dynamodb_backend_reads_env_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from abt.checkpoint.backends.dynamodb import DynamoDbBackend

    monkeypatch.setenv("ABT_CHECKPOINT_DYNAMODB_TABLE", "env-cp")
    monkeypatch.setenv("ABT_CHECKPOINT_DYNAMODB_REGION", "us-east-2")
    monkeypatch.setenv("ABT_CHECKPOINT_DYNAMODB_TTL_SECONDS", "3600")
    monkeypatch.setenv("ABT_CHECKPOINT_DYNAMODB_COMPRESSION", "true")

    captured: dict = {}
    fake_mod = _make_fake_dynamodb_module(captured)
    with patch.dict("sys.modules", {"langgraph_checkpoint_aws": fake_mod}):
        backend = DynamoDbBackend()
        async with backend.build(spec_config={}, workspace_dir=tmp_path):
            pass

    assert captured["table_name"] == "env-cp"
    assert captured["region_name"] == "us-east-2"
    assert captured["ttl_seconds"] == 3600
    assert captured["enable_checkpoint_compression"] is True


@pytest.mark.anyio
async def test_dynamodb_backend_config_wins_over_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Explicit config entries take precedence over env vars — standard rule."""
    from abt.checkpoint.backends.dynamodb import DynamoDbBackend

    monkeypatch.setenv("ABT_CHECKPOINT_DYNAMODB_TABLE", "from-env")
    monkeypatch.setenv("ABT_CHECKPOINT_DYNAMODB_TTL_SECONDS", "60")

    captured: dict = {}
    fake_mod = _make_fake_dynamodb_module(captured)
    with patch.dict("sys.modules", {"langgraph_checkpoint_aws": fake_mod}):
        backend = DynamoDbBackend()
        async with backend.build(
            spec_config={"table_name": "from-config", "ttl_seconds": 9999},
            workspace_dir=tmp_path,
        ):
            pass
    assert captured["table_name"] == "from-config"
    assert captured["ttl_seconds"] == 9999


def test_required_tables_schema_create_table_payload_has_pk_sk():
    """The create_table payload MUST NOT contain TimeToLiveSpecification —
    boto's CreateTable API rejects that key and callers splat this dict
    directly into ``create_table(**payload)``."""
    from abt.checkpoint.backends.dynamodb import required_tables_schema

    schema = required_tables_schema(table_name="my-cp")
    cp = schema["checkpoints"]
    assert cp["TableName"] == "my-cp"
    assert {k["AttributeName"] for k in cp["KeySchema"]} == {"PK", "SK"}
    assert {a["AttributeName"] for a in cp["AttributeDefinitions"]} == {"PK", "SK"}
    assert "TimeToLiveSpecification" not in cp, (
        "create_table payload must not include TimeToLiveSpecification — "
        "boto's CreateTable API raises ParamValidationError on unknown keys."
    )


def test_required_tables_schema_ttl_payload_matches_update_ttl_api():
    """The TTL payload MUST match boto's update_time_to_live signature
    exactly — ``TableName`` + ``TimeToLiveSpecification`` — so callers can
    splat it without filtering."""
    from abt.checkpoint.backends.dynamodb import required_tables_schema

    schema = required_tables_schema(table_name="my-cp")
    ttl = schema["time_to_live"]
    assert ttl["TableName"] == "my-cp"
    assert ttl["TimeToLiveSpecification"]["AttributeName"] == "ttl"
    assert ttl["TimeToLiveSpecification"]["Enabled"] is True
    assert set(ttl) == {"TableName", "TimeToLiveSpecification"}


def test_required_tables_schema_honours_custom_ttl_attribute():
    from abt.checkpoint.backends.dynamodb import required_tables_schema

    schema = required_tables_schema(table_name="cp", ttl_attribute="expiresEpoch")
    assert schema["time_to_live"]["TimeToLiveSpecification"]["AttributeName"] == "expiresEpoch"


def test_dynamodb_extra_configurable_is_empty():
    from abt.checkpoint.backends.dynamodb import dynamodb_backend

    assert dynamodb_backend.extra_configurable({}) == {}


def test_dynamodb_registered_in_registry():
    from abt.checkpoint.registry import get_backend

    get_backend("dynamodb")
