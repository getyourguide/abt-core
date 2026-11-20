"""model_rate_limit: one Redis window shared by every worker, failing open when Redis is unavailable."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import fakeredis
import fakeredis.aioredis as fakeredis_aioredis
import pytest
from pydantic import ValidationError

from abt.infra.llm.model_rate_limit import ModelRateLimitMiddleware, seconds_to_wait
from abt.middleware.builtins import ModelRateLimitSettings, _model_rate_limit_factory
from abt.middleware.registry import FactoryContext

URL = "redis://fleet:6379"
KEY = "abt:ratelimit:model:scope-a"


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture(autouse=True)
def _redis_from_url(server: fakeredis.FakeServer):
    """Every ``from_url`` (async and sync) opens a fresh client on the one shared server, like a real fleet."""
    with (
        patch("redis.asyncio.Redis.from_url", lambda *_a, **_k: fakeredis_aioredis.FakeRedis(server=server)),
        patch("redis.Redis.from_url", lambda *_a, **_k: fakeredis.FakeRedis(server=server)),
    ):
        yield


def _worker(limit: int = 2, *, max_wait: float = 120.0) -> ModelRateLimitMiddleware:
    return ModelRateLimitMiddleware(
        redis_url=URL, scope="scope-a", requests_per_minute=limit, max_wait_seconds=max_wait
    )


async def _call(mw: ModelRateLimitMiddleware) -> str:
    async def handler(_request: Any) -> str:
        return "response"

    return await mw.awrap_model_call(object(), handler)


class TestSecondsToWait:
    @pytest.mark.parametrize("count", [1, 5])
    def test_within_the_limit_is_admitted(self, count: int) -> None:
        assert seconds_to_wait(count, 5, 30_000) == 0.0

    def test_over_the_limit_waits_for_the_window_then_jitters(self) -> None:
        wait = seconds_to_wait(6, 5, 30_000)
        assert 30.0 <= wait <= 31.0

    def test_an_expired_ttl_does_not_go_negative(self) -> None:
        assert 0.0 <= seconds_to_wait(6, 5, -2) <= 1.0


class TestFleetLimit:
    async def test_calls_past_the_limit_wait_for_the_window_to_reset(
        self, server: fakeredis.FakeServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)
            await fakeredis_aioredis.FakeRedis(server=server).delete(KEY)  # the window rolls over

        monkeypatch.setattr("abt.infra.llm.model_rate_limit.asyncio.sleep", fake_sleep)
        worker = _worker(limit=2)
        for _ in range(2):
            assert await _call(worker) == "response"
        assert waits == []

        assert await _call(worker) == "response"
        assert len(waits) == 1
        assert 59.0 <= waits[0] <= 61.0

    async def test_workers_share_one_limit(self, server: fakeredis.FakeServer, monkeypatch: pytest.MonkeyPatch) -> None:
        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)
            await fakeredis_aioredis.FakeRedis(server=server).delete(KEY)

        monkeypatch.setattr("abt.infra.llm.model_rate_limit.asyncio.sleep", fake_sleep)
        first, second = _worker(limit=3), _worker(limit=3)
        for worker in (first, second, first, second):
            await _call(worker)
        assert len(waits) == 1  # four calls, three slots: only the fourth waited

    async def test_scopes_do_not_share_a_window(self) -> None:
        a = _worker(limit=1)
        b = ModelRateLimitMiddleware(redis_url=URL, scope="scope-b", requests_per_minute=1, max_wait_seconds=120)
        # Both admitted without sleeping: a real sleep here would hang the test for a minute.
        assert await _call(a) == "response"
        assert await _call(b) == "response"

    def test_sync_model_calls_are_limited_too(
        self, server: fakeredis.FakeServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        waits: list[float] = []

        def fake_sleep(seconds: float) -> None:
            waits.append(seconds)
            fakeredis.FakeRedis(server=server).delete(KEY)

        monkeypatch.setattr("abt.infra.llm.model_rate_limit.time.sleep", fake_sleep)
        worker = _worker(limit=1)
        assert worker.wrap_model_call(object(), lambda _r: "response") == "response"
        assert worker.wrap_model_call(object(), lambda _r: "response") == "response"
        assert len(waits) == 1


class TestWaitMetric:
    """The metric measures time spent waiting for a slot, not the Redis round trip of an immediate admit."""

    async def test_immediate_admit_records_nothing(self) -> None:
        with patch("abt.infra.llm.model_rate_limit.record_model_rate_limit_wait") as record:
            await _call(_worker(limit=5))
        record.assert_not_called()

    async def test_a_held_call_records_how_long_it_waited(
        self, server: fakeredis.FakeServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_sleep(_seconds: float) -> None:
            await fakeredis_aioredis.FakeRedis(server=server).delete(KEY)

        monkeypatch.setattr("abt.infra.llm.model_rate_limit.asyncio.sleep", fake_sleep)
        worker = _worker(limit=1)
        await _call(worker)
        with patch("abt.infra.llm.model_rate_limit.record_model_rate_limit_wait") as record:
            await _call(worker)
        record.assert_called_once()

    def test_sync_immediate_admit_records_nothing(self) -> None:
        with patch("abt.infra.llm.model_rate_limit.record_model_rate_limit_wait") as record:
            _worker(limit=5).wrap_model_call(object(), lambda _r: "response")
        record.assert_not_called()


class TestFailOpen:
    async def test_unreachable_redis_admits_the_call_and_warns_once(self, caplog: pytest.LogCaptureFixture) -> None:
        def refuse(*_a: Any, **_k: Any) -> Any:
            raise ConnectionError("redis down")

        worker = _worker()
        attempts = 0

        def counting_refuse(*a: Any, **k: Any) -> Any:
            nonlocal attempts
            attempts += 1
            return refuse(*a, **k)

        with patch("redis.asyncio.Redis.from_url", counting_refuse), caplog.at_level(logging.WARNING):
            assert await _call(worker) == "response"
            assert await _call(worker) == "response"
        warnings = [r for r in caplog.records if "Redis unreachable" in r.getMessage()]
        assert len(warnings) == 1
        assert attempts == 1  # the second call skipped Redis instead of paying the timeout again

    async def test_a_call_that_cannot_get_a_slot_in_time_is_sent_anyway(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def no_sleep(_seconds: float) -> None:
            raise AssertionError("must not sleep past max_wait_seconds")

        monkeypatch.setattr("abt.infra.llm.model_rate_limit.asyncio.sleep", no_sleep)
        worker = _worker(limit=1, max_wait=5.0)
        await _call(worker)
        with caplog.at_level(logging.WARNING):
            assert await _call(worker) == "response"  # the window resets in 60s, longer than max_wait
        assert any("sending the call anyway" in r.getMessage() for r in caplog.records)


class TestFactory:
    CTX = FactoryContext(model_id="bedrock:model-x")

    def test_without_a_redis_url_it_is_a_no_op(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ABT_WATCH_QUEUE", raising=False)
        assert _model_rate_limit_factory(ModelRateLimitSettings(requests_per_minute=10), self.CTX) == []

    def test_scope_defaults_to_the_agent_model(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ABT_WATCH_QUEUE", URL)
        [mw] = _model_rate_limit_factory(ModelRateLimitSettings(requests_per_minute=10), self.CTX)
        assert mw._key == "abt:ratelimit:model:bedrock:model-x"

    def test_explicit_scope_and_url_env_win(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("RATE_LIMIT_REDIS", URL)
        settings = ModelRateLimitSettings(requests_per_minute=10, scope="shared", redis_url_env="RATE_LIMIT_REDIS")
        [mw] = _model_rate_limit_factory(settings, self.CTX)
        assert mw._key == "abt:ratelimit:model:shared"

    @pytest.mark.parametrize("bad", [{"requests_per_minute": 0}, {"requests_per_minute": 5, "max_wait_seconds": 0}, {}])
    def test_invalid_settings_are_rejected(self, bad: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            ModelRateLimitSettings(**bad)
