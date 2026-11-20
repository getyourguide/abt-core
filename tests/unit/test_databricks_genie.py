"""Unit tests for abt.integrations.databricks.genie (managed Genie One MCP flow)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import httpx2
import pytest

from abt.integrations._resilience import IntegrationError
from abt.integrations.databricks import genie


class FakeSession:
    """Scripted MCP session: ``responses`` maps tool name -> list of payload dicts (popped in order)."""

    def __init__(self, responses: dict[str, list[dict]], *, text: dict[str, str] | None = None):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.text = text or {}
        self.calls: list[tuple[str, dict]] = []

    async def initialize(self):
        return None

    async def call_tool(self, name, arguments=None, **kwargs):
        self.calls.append((name, dict(arguments or {})))
        payload = self.responses[name].pop(0)
        body = self.text.get(name, json.dumps(payload))
        return SimpleNamespace(is_error=False, structured_content=payload, content=[SimpleNamespace(text=body)])


def _patch_session(fake):
    @asynccontextmanager
    async def _open(url, headers):
        yield fake

    return patch.object(genie, "_open_session", _open)


def _patch_client(host="https://ws.example.com/"):
    cfg = SimpleNamespace(host=host, workspace_id="1234", authenticate=lambda: {"Authorization": "Bearer t"})
    return patch.object(genie, "get_databricks_client", return_value=SimpleNamespace(config=cfg))


_IDS = {"conversation_id": "c1", "response_id": "r1"}
GATEWAY = "https://ws.example.com/ai-gateway/mcp-services/system.ai.genie_one_mcp?o=1234"


@pytest.fixture(autouse=True)
def _no_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_DATABRICKS_GENIE_MCP_URL", raising=False)


def test_genie_mcp_url_defaults_to_unity_gateway() -> None:
    assert genie.genie_mcp_url("https://ws.example.com/", workspace_id="1234") == (
        "https://ws.example.com/ai-gateway/mcp-services/system.ai.genie_one_mcp?o=1234"
    )


def test_genie_mcp_url_without_workspace_id_has_no_query() -> None:
    assert genie.genie_mcp_url("https://ws.example.com") == (
        "https://ws.example.com/ai-gateway/mcp-services/system.ai.genie_one_mcp"
    )


def test_genie_mcp_url_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_DATABRICKS_GENIE_MCP_URL", "https://override.example/mcp")
    assert genie.genie_mcp_url("https://ws.example.com/", workspace_id="1234") == ("https://override.example/mcp")


def test_ask_genie_resolves_workspace_id_from_sdk_when_config_lacks_it() -> None:
    cfg = SimpleNamespace(host="https://ws.example.com", workspace_id=None, authenticate=lambda: {})
    client = SimpleNamespace(config=cfg, get_workspace_id=lambda: 1234)
    fake = FakeSession({genie._TOOL_ASK: [{**_IDS, "status": "completed", "final_answer": "x"}]})
    with patch.object(genie, "get_databricks_client", return_value=client), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["url"] == GATEWAY


def test_ask_genie_override_skips_workspace_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_DATABRICKS_GENIE_MCP_URL", "https://override.example/mcp")
    cfg = SimpleNamespace(host="https://ws.example.com", workspace_id=None, authenticate=lambda: {})

    def _no_lookup() -> int:
        raise AssertionError("workspace id must not be resolved when the URL is overridden")

    client = SimpleNamespace(config=cfg, get_workspace_id=_no_lookup)
    fake = FakeSession({genie._TOOL_ASK: [{**_IDS, "status": "completed", "final_answer": "x"}]})
    with patch.object(genie, "get_databricks_client", return_value=client), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["url"] == "https://override.example/mcp"


def test_ask_genie_polls_until_completed_and_fetches_query_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)
    poll_text = (
        "<!-- agent: hidden directive -->\n**Status:** completed\nNet revenue was **42**.\n"
        "[Explore in Databricks](https://ws/one/chat/threads/c1)\n<!-- agent: Tool-call IDs\n- x\n-->"
    )
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "in_progress"}],
            genie._TOOL_POLL: [
                {**_IDS, "status": "in_progress"},
                {
                    **_IDS,
                    "status": "completed",
                    "final_answer": "Net revenue was **42**.",
                    "deep_link": "https://ws/one/chat/threads/c1",
                    "query_items": [{"item_id": "pub_1_output"}],
                },
            ],
            genie._TOOL_RESULT: [{"columns": ["n"], "rows": [[42]]}],
        },
        text={genie._TOOL_POLL: poll_text, genie._TOOL_RESULT: "| n |\n| --- |\n| 42 |"},
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("net revenue?", poll_timeout_seconds=5)

    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK, genie._TOOL_POLL, genie._TOOL_POLL, genie._TOOL_RESULT]
    assert fake.calls[0][1] == {"question": "net revenue?"}
    assert fake.calls[1][1] == _IDS
    assert fake.calls[3][1] == {**_IDS, "item_id": "pub_1_output"}
    assert info["status"] == "completed"
    assert info["final_answer"] == "Net revenue was **42**."
    assert info["deep_link"] == "https://ws/one/chat/threads/c1"
    assert info["query_results"] == ["| n |\n| --- |\n| 42 |"]
    assert "agent:" not in info["body"]
    assert "Net revenue" in info["body"]
    assert info["url"] == GATEWAY


def test_ask_genie_passes_conversation_id() -> None:
    fake = FakeSession(
        {genie._TOOL_ASK: [{"conversation_id": "c9", "response_id": "r1", "status": "completed", "final_answer": "x"}]}
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q", conversation_id="c9")
    assert fake.calls[0][1] == {"question": "q", "conversation_id": "c9"}
    assert info["conversation_id"] == "c9"


def test_ask_genie_timeout_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "in_progress"}],
            genie._TOOL_POLL: [{**_IDS, "status": "in_progress"}] * 5,
            genie._TOOL_CANCEL: [{}],
        }
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q", poll_timeout_seconds=0)
    assert info["status"] == "in_progress"
    assert "did not complete" in info["error"]
    assert fake.calls[-1] == (genie._TOOL_CANCEL, {"conversation_id": "c1"})
    assert info["query_results"] == []


def test_ask_genie_failed_status_sets_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "in_progress"}],
            genie._TOOL_POLL: [{**_IDS, "status": "failed", "final_answer": "no tables match"}],
        }
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["status"] == "failed"
    assert "no tables match" in info["error"]


def test_ask_genie_is_error_result_raises_integration_error() -> None:
    class ErrSession(FakeSession):
        async def call_tool(self, name, arguments=None, **kwargs):
            return SimpleNamespace(is_error=True, structured_content=None, content=[SimpleNamespace(text="boom")])

    with _patch_client(), _patch_session(ErrSession({})), pytest.raises(IntegrationError, match="boom"):
        genie.ask_genie("q")


def test_ask_genie_empty_question() -> None:
    with pytest.raises(ValueError, match="empty"):
        genie.ask_genie("   ")


def test_ask_genie_http_403_gets_preview_hint() -> None:
    @asynccontextmanager
    async def _boom(url, headers):
        req = httpx2.Request("POST", url)
        raise httpx2.HTTPStatusError("forbidden", request=req, response=httpx2.Response(403, request=req))
        yield  # pragma: no cover

    with _patch_client(), patch.object(genie, "_open_session", _boom), pytest.raises(IntegrationError) as ei:
        genie.ask_genie("q")
    assert ei.value.status_code == 403
    assert "Managed MCP Servers" in (ei.value.hint or "")


def test_ask_genie_maps_exception_group() -> None:
    @asynccontextmanager
    async def _boom(url, headers):
        req = httpx2.Request("POST", url)
        err = httpx2.HTTPStatusError("nf", request=req, response=httpx2.Response(404, request=req))
        raise ExceptionGroup("tg", [err])
        yield  # pragma: no cover

    with _patch_client(), patch.object(genie, "_open_session", _boom), pytest.raises(IntegrationError) as ei:
        genie.ask_genie("q")
    assert ei.value.status_code == 404


def test_format_markdown_answer_and_query_results() -> None:
    md = genie.format_genie_result_markdown(
        {
            "conversation_id": "c1",
            "response_id": "r1",
            "status": "completed",
            "final_answer": "There are **42**.",
            "deep_link": "https://ws/one/chat/threads/c1",
            "body": "ignored when final_answer present",
            "query_results": ["| n |\n| --- |\n| 42 |"],
            "error": None,
        }
    )
    assert md.startswith("# Genie One answer")
    assert "c1" in md and "conversation_id" in md
    assert "https://ws/one/chat/threads/c1" in md
    assert "There are **42**." in md
    assert "## Query result 1" in md and "| 42 |" in md
    assert "ignored" not in md


def test_format_markdown_error_and_body_fallback() -> None:
    md = genie.format_genie_result_markdown(
        {"conversation_id": "c1", "status": "failed", "final_answer": None, "body": "raw body", "error": "boom"}
    )
    assert "## Error" in md and "boom" in md
    assert "raw body" in md


def test_ask_genie_markdown_delegates() -> None:
    with patch.object(genie, "ask_genie", return_value={"status": "completed", "conversation_id": "c1"}) as mock:
        out = genie.ask_genie_markdown("q", conversation_id="c1", poll_timeout_seconds=7)
    mock.assert_called_once_with("q", conversation_id="c1", poll_timeout_seconds=7, credentials=None)
    assert "completed" in out


def test_ask_genie_terminal_reply_without_body_polls_once() -> None:
    """Server variants that only return IDs + a terminal status from genie_ask: one poll fetches the answer."""
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "completed"}],
            genie._TOOL_POLL: [{**_IDS, "status": "completed", "final_answer": "42"}],
        },
        text={genie._TOOL_ASK: ""},
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK, genie._TOOL_POLL]
    assert info["final_answer"] == "42"


def test_ask_genie_terminal_reply_with_inline_answer_does_not_poll() -> None:
    fake = FakeSession({genie._TOOL_ASK: [{**_IDS, "status": "completed", "final_answer": "inline"}]})
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK]
    assert info["final_answer"] == "inline"


def test_ask_genie_missing_ids_terminal_returns_what_server_said() -> None:
    fake = FakeSession({genie._TOOL_ASK: [{"status": "completed", "final_answer": "streamed"}]})
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK]
    assert info["final_answer"] == "streamed"
    assert info["conversation_id"] is None


def test_ask_genie_missing_ids_in_progress_raises() -> None:
    fake = FakeSession({genie._TOOL_ASK: [{"status": "in_progress"}]})
    with _patch_client(), _patch_session(fake), pytest.raises(IntegrationError, match="no conversation_id"):
        genie.ask_genie("q")


def test_ask_genie_incomplete_status_still_fetches_query_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "in_progress"}],
            genie._TOOL_POLL: [
                {**_IDS, "status": "incomplete", "final_answer": "partial", "query_items": [{"item_id": "i1"}]}
            ],
            genie._TOOL_RESULT: [{"rows": [[1]]}],
        },
        text={genie._TOOL_RESULT: ""},
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["status"] == "incomplete"
    assert info["error"] is None
    # No text body from the result tool -> falls back to pretty JSON of the payload.
    assert json.loads(info["query_results"][0]) == {"rows": [[1]]}


def test_ask_genie_skips_query_items_without_item_id(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSession(
        {genie._TOOL_ASK: [{**_IDS, "status": "completed", "final_answer": "a", "query_items": [{"x": 1}, "junk"]}]}
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["query_results"] == []
    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK]


def test_ask_genie_poll_is_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)

    class Sess(FakeSession):
        async def call_tool(self, name, arguments=None, **kwargs):
            if name == genie._TOOL_POLL:
                return SimpleNamespace(
                    is_error=True, structured_content=None, content=[SimpleNamespace(text="poll broke")]
                )
            return await super().call_tool(name, arguments)

    fake = Sess({genie._TOOL_ASK: [{**_IDS, "status": "in_progress"}]})
    with _patch_client(), _patch_session(fake), pytest.raises(IntegrationError, match="poll broke"):
        genie.ask_genie("q")


def test_payload_falls_back_to_json_text_then_empty() -> None:
    json_only = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text='{"status": "completed"}')])
    assert genie._payload(json_only) == {"status": "completed"}
    markdown_only = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text="**Status:** done")])
    assert genie._payload(markdown_only) == {}
    json_list = SimpleNamespace(structured_content=None, content=[SimpleNamespace(text="[1, 2]")])
    assert genie._payload(json_list) == {}
    assert genie._payload(SimpleNamespace(structured_content=None, content=None)) == {}


def test_ask_genie_markdown_only_reply_uses_body_as_answer() -> None:
    """No structuredContent at all: status unknown, no polling, body becomes the answer."""
    fake = FakeSession(
        {genie._TOOL_ASK: [{}]}, text={genie._TOOL_ASK: "<!-- agent: x -->\n**Status:** completed\nBody answer"}
    )

    class NoStructured(FakeSession):
        async def call_tool(self, name, arguments=None, **kwargs):
            r = await super().call_tool(name, arguments)
            r.structured_content = None
            return r

    fake.__class__ = NoStructured
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["status"] is None
    assert "Body answer" in info["body"]
    assert "agent:" not in info["body"]
    md = genie.format_genie_result_markdown(info)
    assert "Body answer" in md


def test_ask_genie_credentials_forwarded_and_host_trailing_slash() -> None:
    fake = FakeSession({genie._TOOL_ASK: [{**_IDS, "status": "completed", "final_answer": "x"}]})
    cfg = SimpleNamespace(
        host="https://ws.example.com///", workspace_id="1234", authenticate=lambda: {"Authorization": "Bearer t"}
    )
    with (
        patch.object(genie, "get_databricks_client", return_value=SimpleNamespace(config=cfg)) as mock_client,
        _patch_session(fake),
    ):
        info = genie.ask_genie("q", credentials={"host": "h", "token": "t"})
    mock_client.assert_called_once_with({"host": "h", "token": "t"})
    assert info["url"] == GATEWAY


def test_ask_genie_non_http_exception_propagates() -> None:
    @asynccontextmanager
    async def _boom(url, headers):
        raise RuntimeError("socket died")
        yield  # pragma: no cover

    with _patch_client(), patch.object(genie, "_open_session", _boom), pytest.raises(RuntimeError, match="socket died"):
        genie.ask_genie("q")


def test_ask_genie_http_500_no_preview_hint_but_retryable() -> None:
    @asynccontextmanager
    async def _boom(url, headers):
        req = httpx2.Request("POST", url)
        raise httpx2.HTTPStatusError("down", request=req, response=httpx2.Response(503, request=req))
        yield  # pragma: no cover

    with _patch_client(), patch.object(genie, "_open_session", _boom), pytest.raises(IntegrationError) as ei:
        genie.ask_genie("q")
    assert ei.value.status_code == 503
    assert ei.value.retryable is True
    assert "Managed MCP Servers" not in (ei.value.hint or "")


def test_format_markdown_minimal_info() -> None:
    md = genie.format_genie_result_markdown({"status": None, "conversation_id": None})
    assert "# Genie One answer" in md
    assert "## Answer" not in md and "## Error" not in md and "Query result" not in md


def _raising_session(exc: BaseException):
    @asynccontextmanager
    async def _boom(url, headers):
        raise exc
        yield  # pragma: no cover

    return patch.object(genie, "_open_session", _boom)


def test_ask_genie_404_swallowed_by_mcp_session_terminated_gets_preview_hint() -> None:
    """a JSON-bodied 404 on initialize reaches us as MCPError('Session terminated')."""
    from mcp.shared.exceptions import MCPError

    err = MCPError(32600, "Session terminated")
    with _patch_client(), _raising_session(ExceptionGroup("tg", [err])), pytest.raises(IntegrationError) as ei:
        genie.ask_genie("q")
    assert ei.value.status_code == 404
    assert "Managed MCP Servers" in (ei.value.hint or "")


def test_ask_genie_401_gets_credential_hint_not_preview_hint() -> None:
    req = httpx2.Request("POST", "https://ws/api/2.0/mcp/genie")
    err = httpx2.HTTPStatusError("unauth", request=req, response=httpx2.Response(401, request=req))
    with _patch_client(), _raising_session(err), pytest.raises(IntegrationError) as ei:
        genie.ask_genie("q")
    assert ei.value.status_code == 401
    assert "expired or invalid" in (ei.value.hint or "")
    assert "Managed MCP Servers" not in (ei.value.hint or "")


def test_ask_genie_connect_error_is_retryable_integration_error() -> None:
    err = httpx.ConnectError("dns down")
    with _patch_client(), _raising_session(ExceptionGroup("tg", [err])), pytest.raises(IntegrationError) as ei:
        genie.ask_genie("q")
    assert ei.value.retryable is True
    assert "ConnectError" in str(ei.value)


def test_ask_genie_one_result_failure_keeps_answer_and_other_results() -> None:
    class Sess(FakeSession):
        async def call_tool(self, name, arguments=None, **kwargs):
            if name == genie._TOOL_RESULT and arguments["item_id"] == "bad":
                self.calls.append((name, dict(arguments)))
                return SimpleNamespace(
                    is_error=True, structured_content=None, content=[SimpleNamespace(text="expired")]
                )
            return await super().call_tool(name, arguments)

    fake = Sess(
        {
            genie._TOOL_ASK: [
                {
                    **_IDS,
                    "status": "completed",
                    "final_answer": "A",
                    "query_items": [{"item_id": "good"}, {"item_id": "bad"}],
                }
            ],
            genie._TOOL_RESULT: [{"rows": [[1]]}],
        },
        text={genie._TOOL_RESULT: "| 1 |"},
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["final_answer"] == "A"
    assert info["query_results"][0] == "| 1 |"
    assert info["query_results"][1].startswith("[ERROR]") and "expired" in info["query_results"][1]
    assert info["error"] is None


def test_ask_genie_cancelled_status_sets_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "in_progress"}],
            genie._TOOL_POLL: [{**_IDS, "status": "cancelled"}],
        }
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert info["status"] == "cancelled"
    assert "status=cancelled" in info["error"]
    md = genie.format_genie_result_markdown(info)
    assert "## Error" in md


def test_ask_genie_unknown_intermediate_status_keeps_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(genie, "_POLL_INTERVAL_SECONDS", 0)
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "submitted"}],
            genie._TOOL_POLL: [
                {**_IDS, "status": "executing_query"},
                {**_IDS, "status": "completed", "final_answer": "ok"},
            ],
        }
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK, genie._TOOL_POLL, genie._TOOL_POLL]
    assert info["status"] == "completed" and info["error"] is None


def test_ask_genie_terminal_ids_json_body_still_polls_once() -> None:
    """The ask reply's text body is just the IDs JSON (default FakeSession) -- must not count as an answer."""
    fake = FakeSession(
        {
            genie._TOOL_ASK: [{**_IDS, "status": "completed"}],
            genie._TOOL_POLL: [{**_IDS, "status": "completed", "final_answer": "fetched", "deep_link": "https://x"}],
        }
    )
    with _patch_client(), _patch_session(fake):
        info = genie.ask_genie("q")
    assert [c[0] for c in fake.calls] == [genie._TOOL_ASK, genie._TOOL_POLL]
    assert info["final_answer"] == "fetched"


def test_ask_genie_failed_without_ids_returns_error_not_answer() -> None:
    fake = FakeSession({genie._TOOL_ASK: [{"status": "failed", "error": "nope"}]})
    with _patch_client(), _patch_session(fake), pytest.raises(IntegrationError, match="no conversation_id"):
        genie.ask_genie("q")
