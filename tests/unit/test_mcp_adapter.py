"""``build_mcp_adapter``: transports, and the HTTP status that ``mcp`` 2.x would otherwise drop.

``mcp`` 2.x turns every non-2xx reply without a JSON-RPC error body into
``MCPError("Server returned an error response")``. Without ``_raise_on_http_error`` an expired token is
retried like an outage and nothing downstream (model, traces, logs) sees the status. The server tests
below run a real local HTTP server so an ``mcp``/``fastmcp`` upgrade that changes this turns them red.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import pytest
import uvicorn
from fastmcp import Context, FastMCP
from mcp.types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult

from abt.infra.exception_root_cause import error_summary, extract_root_cause
from abt.mcps import adapter as mcp_adapter
from abt.mcps.error_policy import is_auth_or_hard_client_error, is_retryable_mcp_error
from abt.mcps.registry import MCPRegistry, MCPSourceConfig
from abt.mcps.tool_loader import McpToolLoader


def _response(status: int, *, method: str = "POST", body: bytes = b"", content_type: str = "text/plain"):
    request = httpx2.Request(method, "https://mcp.example.com/mcp")
    return httpx2.Response(status, content=body, headers={"content-type": content_type}, request=request)


@pytest.mark.parametrize(
    ("status", "body", "content_type"),
    [
        (502, b"Bad Gateway", "text/html"),
        (401, b'{"message": "Unauthorized"}', "application/json"),  # JSON, but not JSON-RPC
        (403, b"", "text/plain"),
        (429, b"slow down", "text/plain"),
        (404, b"Not Found", "text/plain"),
    ],
)
async def test_failed_post_without_jsonrpc_body_raises_with_status(status: int, body: bytes, content_type: str) -> None:
    with pytest.raises(httpx2.HTTPStatusError) as exc_info:
        await mcp_adapter._raise_on_http_error(_response(status, body=body, content_type=content_type))

    assert exc_info.value.response.status_code == status
    assert exc_info.value.request.url.host == "mcp.example.com"


@pytest.mark.parametrize(
    "response",
    [
        _response(
            400,
            body=b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad args"}}',
            content_type="application/json",
        ),  # spec-correct JSON-RPC error: the SDK reports it
        _response(405, method="GET", body=b"no stream", content_type="text/plain"),  # server has no GET stream
        _response(200, body=b"ok"),
        _response(202),
    ],
    ids=["jsonrpc-error-body", "get-405", "ok", "accepted"],
)
async def test_other_responses_are_left_to_the_sdk(response) -> None:
    await mcp_adapter._raise_on_http_error(response)


def test_http_source_uses_streamable_http_with_headers_and_the_status_hook() -> None:
    adapter = mcp_adapter.build_mcp_adapter(
        {"transport": "http", "url": "https://x.example.com/sse-gateway/mcp", "headers": {"Authorization": "Bearer t"}}
    )

    transport = adapter.client.transport
    assert type(transport).__name__ == "StreamableHttpTransport"  # a "/sse" in the URL must not pick SSE
    assert transport.headers["Authorization"] == "Bearer t"
    client = transport.httpx_client_factory(headers={"Authorization": "Bearer t"})
    assert mcp_adapter._raise_on_http_error in client.event_hooks["response"]


def test_stdio_source_uses_stdio_transport() -> None:
    adapter = mcp_adapter.build_mcp_adapter(
        {"transport": "stdio", "command": "python", "args": ["server.py"], "env": {"K": "v"}}
    )

    transport = adapter.client.transport
    assert type(transport).__name__ == "StdioTransport"
    assert (transport.command, transport.args, transport.env) == ("python", ["server.py"], {"K": "v"})


def test_unknown_transport_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported MCP transport 'grpc'"):
        mcp_adapter.build_mcp_adapter({"transport": "grpc", "url": "x://y"})


def test_websocket_is_rejected_with_a_migration_hint() -> None:
    with pytest.raises(ValueError, match="WebSocket has no FastMCP transport"):
        mcp_adapter.build_mcp_adapter({"transport": "websocket", "url": "ws://x"})


# --- real HTTP server -------------------------------------------------------------------------


class _FailingServer:
    """A real HTTP server that answers every POST with a fixed failure and counts them."""

    def __init__(self, status: int, body: bytes, content_type: str, *, port: int = 0) -> None:
        self.posts = 0
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"

        async def app(scope, receive, send):
            if scope["type"] != "http":
                return
            request_body = b""
            while True:
                message = await receive()
                request_body += message.get("body", b"")
                if not message.get("more_body"):
                    break
            # `posts` counts real attempts: `auto` mode's `server/discover` probe is a negotiation, not a retry.
            if b'"server/discover"' not in request_body:
                self.posts += 1
            await send(
                {"type": "http.response.start", "status": status, "headers": [(b"content-type", content_type.encode())]}
            )
            await send({"type": "http.response.body", "body": body})

        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> _FailingServer:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self._server.started, "test server did not start"
        return self

    def __exit__(self, *_: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture
def unauthorized() -> Iterator[_FailingServer]:
    with _FailingServer(401, b'{"message": "Unauthorized"}', "application/json") as server:
        yield server


@pytest.fixture
def bad_gateway() -> Iterator[_FailingServer]:
    with _FailingServer(502, b"Bad Gateway", "text/plain") as server:
        yield server


async def _load_error(server: _FailingServer) -> BaseException:
    adapter = mcp_adapter.build_mcp_adapter({"transport": "http", "url": server.url})
    with pytest.raises(BaseException) as exc_info:
        await asyncio.wait_for(adapter.list_tools(), 20)
    return exc_info.value


async def test_unauthorized_server_surfaces_401_and_is_classified_as_auth(unauthorized: _FailingServer) -> None:
    error = await _load_error(unauthorized)

    root = extract_root_cause(error)
    assert isinstance(root, httpx2.HTTPStatusError)
    assert root.response.status_code == 401
    assert "401" in error_summary(error)
    assert is_auth_or_hard_client_error(root) == (True, False)
    assert not is_retryable_mcp_error(root)


async def test_bad_gateway_surfaces_502_and_is_retryable(bad_gateway: _FailingServer) -> None:
    error = await _load_error(bad_gateway)

    root = extract_root_cause(error)
    assert isinstance(root, httpx2.HTTPStatusError)
    assert root.response.status_code == 502
    assert is_retryable_mcp_error(root)


def _loader_for(url: str, *, retries: int) -> McpToolLoader:
    registry = MCPRegistry()
    registry.register(MCPSourceConfig(name="srv", transport="http", client_config={"transport": "http", "url": url}))
    return McpToolLoader(registry)


def _effective(*, retries: int) -> SimpleNamespace:
    return SimpleNamespace(
        mcp_tool_cache_ttl_seconds=0,
        mcp_get_tools_timeout_seconds=20,
        mcp_source_max_concurrency=1,
        mcp_get_tools_retries=retries,
        mcp_get_tools_retry_base_ms=1,
        sanitize_schemas=True,
        min_offload_chars=4000,
    )


async def test_loader_does_not_retry_an_auth_failure(unauthorized: _FailingServer) -> None:
    loader = _loader_for(unauthorized.url, retries=2)

    with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=2)):
        assert await loader.connect_and_load_async("srv") == []

    assert unauthorized.posts == 1  # a retried 401 would be 3+: the budget burned on a permanent failure


async def test_loader_retries_a_server_error_up_to_the_budget(bad_gateway: _FailingServer) -> None:
    loader = _loader_for(bad_gateway.url, retries=2)

    with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=2)):
        assert await loader.connect_and_load_async("srv") == []

    assert bad_gateway.posts == 3  # first attempt + 2 retries


def _free_port_containing(digits: str) -> int:
    """A currently free local port whose decimal form contains *digits*."""
    for port in range(20000, 60000):
        if digits not in str(port):
            continue
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise AssertionError(f"no free port containing {digits}")


@pytest.mark.parametrize("digits", ["401", "403", "400", "422"])
async def test_loader_retries_a_server_error_whatever_digits_its_port_has(digits: str) -> None:
    """The URL is part of the error text; ``:59403`` is not a 403 and must not end the retries after one try."""
    port = _free_port_containing(digits)
    with _FailingServer(502, b"Bad Gateway", "text/plain", port=port) as bad_gateway:
        loader = _loader_for(bad_gateway.url, retries=2)

        with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=2)):
            assert await loader.connect_and_load_async("srv") == []

        assert digits in str(bad_gateway.port)
        assert bad_gateway.posts == 3  # first attempt + 2 retries


async def test_model_sees_status_and_server_message_for_a_failed_call(bad_gateway: _FailingServer) -> None:
    """What the agent is told: the real error from a real server, through ``format_tool_error``."""
    from abt.infra.llm.tool_error_unwrap import format_tool_error

    message = format_tool_error(await _load_error(bad_gateway))

    assert "HTTP 502" in message
    assert "transient" in message
    assert "Details: Bad Gateway" in message  # the server's own text, not "Server returned an error response"
    assert "Server returned an error response" not in message


def test_building_an_adapter_does_not_emit_the_beta_warning() -> None:
    """`langchain.mcp` warns on every construction; that would repeat in every run's logs."""
    import warnings

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default")
        mcp_adapter.build_mcp_adapter({"transport": "http", "url": "https://x.example.com/mcp"})

    assert [str(w.message) for w in caught if "beta" in str(w.message)] == []


# --- transports ---------------------------------------------------------------------------------


def test_http_source_maps_to_streamable_http() -> None:
    transport = mcp_adapter.build_mcp_adapter(
        {"transport": "http", "url": "https://x.example.com/mcp"}
    ).client.transport

    assert type(transport).__name__ == "StreamableHttpTransport"


def test_sse_source_still_works() -> None:
    transport = mcp_adapter.build_mcp_adapter({"transport": "sse", "url": "https://x.example.com/sse"}).client.transport

    assert type(transport).__name__ == "SSETransport"


@pytest.mark.parametrize(
    ("client_config", "expected"),
    [
        ({"url": "https://x.example.com/mcp"}, "StreamableHttpTransport"),  # the documented plugin example
        ({"command": "python", "args": []}, "StdioTransport"),
    ],
)
def test_transport_is_inferred_when_a_plugin_omits_it(client_config: dict, expected: str) -> None:
    """The documented ``abt.mcp_loaders`` example passes ``{"url": ...}`` alone; that must be accepted."""
    assert type(mcp_adapter.build_mcp_adapter(client_config).client.transport).__name__ == expected


def test_source_timeouts_reach_the_http_client() -> None:
    transport = mcp_adapter.build_mcp_adapter(
        {"transport": "http", "url": "https://x.example.com/mcp", "timeout": 7, "sse_read_timeout": 90}
    ).client.transport

    timeout = transport.httpx_client_factory().timeout
    assert (timeout.connect, timeout.read) == (7, 90)


def test_default_http_timeouts_are_the_mcp_defaults() -> None:
    transport = mcp_adapter.build_mcp_adapter(
        {"transport": "http", "url": "https://x.example.com/mcp"}
    ).client.transport

    timeout = transport.httpx_client_factory().timeout
    assert (timeout.connect, timeout.read) == (30, 300)


def test_stdio_cwd_is_honoured() -> None:
    transport = mcp_adapter.build_mcp_adapter(
        {"transport": "stdio", "command": "python", "args": [], "cwd": "/work"}
    ).client.transport

    assert transport.cwd == "/work"


def test_unsupported_options_are_warned_about_not_silently_dropped(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="abt.mcps.adapter"):
        mcp_adapter.build_mcp_adapter(
            {"transport": "http", "url": "https://x.example.com/mcp", "session_kwargs": {}, "terminate_on_close": True}
        )

    assert "session_kwargs, terminate_on_close" in caplog.text


def test_non_bearer_auth_object_is_warned_about(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="abt.mcps.adapter"):
        transport = mcp_adapter.build_mcp_adapter(
            {"transport": "http", "url": "https://x.example.com/mcp", "auth": object()}
        ).client.transport

    assert "ignoring `auth`" in caplog.text
    assert transport.auth is None


# --- a real, working MCP server -----------------------------------------------------------------


def _watch_probes(app, *, on_probe, reject):
    """Wrap `app` to report each ``server/discover`` probe; `reject` answers it with a 400, as a classic server does."""

    async def wrapped(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        if b'"server/discover"' in body:
            on_probe()
            if reject:
                await send(
                    {"type": "http.response.start", "status": 400, "headers": [(b"content-type", b"text/plain")]}
                )
                return await send({"type": "http.response.body", "body": b"Bad Request"})
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await app(scope, replay, send)

    return wrapped


class _Server:
    """A real FastMCP server on a local port (served from a thread)."""

    def __init__(self, *, classic: bool = False) -> None:
        self.probes = 0
        mcp = FastMCP("parity")

        @mcp.tool()
        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        @mcp.tool()
        def big() -> str:
            """Return a large text result."""
            return "x" * 6000

        @mcp.tool()
        def big_boom() -> str:
            """Always fails with a very large message."""
            raise ValueError("e" * 6000)

        @mcp.tool()
        def boom() -> str:
            """Always fails."""
            raise ValueError("deliberate tool failure")

        @mcp.tool()
        async def needs_input(ctx: Context):
            """Asks the client a question mid-call (MCP multi-round-trip "guard" pattern, SEP-2322)."""
            if ctx.input_responses is None:
                form = ElicitRequestFormParams(
                    mode="form",
                    message="what is your name?",
                    requested_schema={"type": "object", "properties": {"name": {"type": "string"}}},
                )
                return InputRequiredResult(
                    input_requests={"name": ElicitRequest(method="elicitation/create", params=form)}
                )
            return "answered"

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        app = _watch_probes(mcp.http_app(path="/mcp"), on_probe=self._count_probe, reject=classic)
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def _count_probe(self) -> None:
        self.probes += 1

    def __enter__(self) -> _Server:
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert self._server.started, "test server did not start"
        return self

    def __exit__(self, *_: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture
def server() -> Iterator[_Server]:
    with _Server() as running:
        yield running


def _call(name: str, **args: object) -> dict:
    return {"type": "tool_call", "name": name, "args": args, "id": "1"}


async def test_real_server_lists_and_calls_tools(server: _Server) -> None:
    tools = {
        t.name: t for t in await mcp_adapter.build_mcp_adapter({"transport": "http", "url": server.url}).list_tools()
    }

    assert {"add", "big", "boom"} <= set(tools)
    message = await tools["add"].ainvoke(_call("add", a=2, b=3))
    assert (message.status, message.content[0]["text"]) == ("success", "5")
    assert tools["add"].metadata["mcp"]["server"]["name"] == "parity"  # tool metadata records the server's identity


async def test_real_server_tool_failure_reaches_the_model_as_an_error_message(server: _Server) -> None:
    tools = {
        t.name: t for t in await mcp_adapter.build_mcp_adapter({"transport": "http", "url": server.url}).list_tools()
    }

    message = await tools["boom"].ainvoke(_call("boom"))

    assert message.status == "error"
    assert "deliberate tool failure" in message.content[0]["text"]


async def test_real_server_large_result_is_offloaded_through_the_loader(server: _Server, tmp_path) -> None:
    from abt.infra.io.workspace import agent_run_dir_var

    token = agent_run_dir_var.set(tmp_path)
    try:
        loader = _loader_for(server.url, retries=0)
        with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=0)):
            tools = {t.name: t for t in await loader.connect_and_load_async("srv")}
        message = await tools["big"].ainvoke(_call("big"))
    finally:
        agent_run_dir_var.reset(token)

    assert "OUTPUT OFFLOADED" in message.content[0]["text"]
    [written] = (tmp_path / "mcp_outputs").iterdir()
    assert written.read_text() == "x" * 6000


async def test_a_modern_era_server_that_asks_for_input_fails_cleanly_instead_of_interrupting(server: _Server) -> None:
    from mcp.shared.exceptions import MCPError

    source = mcp_adapter.build_mcp_adapter({"transport": "http", "url": server.url})  # auto -> modern
    tools = {t.name: t for t in await source.list_tools()}

    with pytest.raises(MCPError, match="Elicitation not supported"):
        await asyncio.wait_for(tools["needs_input"].ainvoke(_call("needs_input")), 30)


# --- review follow-ups ----------------------------------------------------------------------------


async def test_jsonrpc_body_without_json_content_type_is_not_passed_through() -> None:
    """The SDK only reads a JSON-RPC error body when the reply is ``application/json``; otherwise it
    drops the status, so the hook must not wave it through on the body alone."""
    body = b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}}'

    with pytest.raises(httpx2.HTTPStatusError):
        await mcp_adapter._raise_on_http_error(_response(400, body=body, content_type="text/plain"))


async def test_oauth_source_leaves_a_401_to_the_auth_flow_but_still_reports_other_failures() -> None:
    """httpx runs response hooks *before* the auth flow sees a response, so raising on a 401 would
    stop an OAuth provider from ever refreshing its token."""
    await mcp_adapter._raise_unless_unauthorized(_response(401, body=b"Unauthorized"))

    with pytest.raises(httpx2.HTTPStatusError):
        await mcp_adapter._raise_unless_unauthorized(_response(502, body=b"Bad Gateway"))


def test_oauth_source_gets_the_401_passthrough_hook_and_bearer_sources_do_not() -> None:
    def hooks(auth: str | None) -> list:
        config = {"transport": "http", "url": "https://x.example.com/mcp", **({"auth": auth} if auth else {})}
        transport = mcp_adapter.build_mcp_adapter(config).client.transport
        return transport.httpx_client_factory().event_hooks["response"]

    assert mcp_adapter._raise_unless_unauthorized in hooks("oauth")
    assert mcp_adapter._raise_on_http_error in hooks("some-bearer-token")
    assert mcp_adapter._raise_on_http_error in hooks(None)


def test_a_zero_timeout_is_a_value_not_unset() -> None:
    transport = mcp_adapter.build_mcp_adapter(
        {"transport": "http", "url": "https://x.example.com/mcp", "timeout": 0, "sse_read_timeout": 0}
    ).client.transport

    timeout = transport.httpx_client_factory().timeout
    assert (timeout.connect, timeout.read) == (0, 0)


@pytest.mark.parametrize("transport", ["websocket", "grpc"])
async def test_a_source_with_an_unsupported_transport_is_skipped_not_fatal(transport: str) -> None:
    """A plugin source with an unsupported transport must be skipped, not fatal: one bad source must not
    take loading (or discovery) down with it."""
    registry = MCPRegistry()
    registry.register(
        MCPSourceConfig(name="bad", transport=transport, client_config={"transport": transport, "url": "x://y"})
    )
    registry.register(
        MCPSourceConfig(
            name="good", transport="http", client_config={"transport": "http", "url": "http://127.0.0.1:1/mcp"}
        )
    )

    with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=0)):
        assert await McpToolLoader(registry).connect_and_load_async("bad") == []

    discovered = await registry.adiscover_all_tools(only=frozenset({"bad"}))
    assert discovered == {"bad": []}


async def test_a_failing_tool_loaded_through_the_loader_returns_an_error_message(server: _Server) -> None:
    """``as_langchain_tool`` sets its own ``handle_tool_error``; this pins that a server-reported failure
    still reaches the model rather than aborting the run."""
    loader = _loader_for(server.url, retries=0)
    with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=0)):
        tools = {t.name: t for t in await loader.connect_and_load_async("srv")}

    message = await tools["boom"].ainvoke(_call("boom"))

    assert message.status == "error"
    assert "deliberate tool failure" in message.content[0]["text"]


async def test_genie_session_goes_through_the_seam_and_reports_http_status(unauthorized: _FailingServer) -> None:
    """Genie shares the seam's client: same status hook, so a 401 is a 401 (not "Server returned an error")."""
    from abt.integrations.databricks import genie

    with pytest.raises(BaseException) as exc_info:
        async with genie._open_session(unauthorized.url, {"Authorization": "Bearer t"}) as session:
            await session.list_tools()

    mapped = genie._map_transport_error(exc_info.value)
    assert mapped is not None
    assert "401" in str(mapped)


def test_genie_http_timeout_is_60s_to_connect_and_300s_to_read() -> None:
    """``timeout=60`` sets connect/write; the read timeout keeps the 300s MCP default."""
    transport = mcp_adapter.build_mcp_adapter(
        {"transport": "http", "url": "https://x.example.com/mcp", "headers": {}, "timeout": 60}
    ).client.transport

    timeout = transport.httpx_client_factory().timeout
    assert (timeout.connect, timeout.read) == (60, 300)


class _RefreshingAuth(httpx2.Auth):
    """Retries a 401 once with a fresh token: what an OAuth provider does in its auth flow."""

    def auth_flow(self, request):
        response = yield request
        if response.status_code == 401:
            request.headers["Authorization"] = "Bearer refreshed"
            yield request


@pytest.fixture
def token_server() -> Iterator[_FailingServer]:
    """401 until the request carries the refreshed token, then 200."""
    with _FailingServer(401, b"Unauthorized", "text/plain") as server:
        original = server._server.config.app

        async def app(scope, receive, send):
            headers = dict(scope.get("headers") or [])
            if headers.get(b"authorization") == b"Bearer refreshed":
                while (await receive()).get("more_body"):
                    pass
                await send(
                    {"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]}
                )
                await send({"type": "http.response.body", "body": b"ok"})
                return
            await original(scope, receive, send)

        server._server.config.app = server._server.config.loaded_app = app
        yield server


@pytest.mark.parametrize(("oauth", "outcome"), [(True, "refreshed"), (False, "raised")])
async def test_oauth_refresh_happens_only_when_the_401_is_left_to_the_auth_flow(
    token_server: _FailingServer, oauth: bool, outcome: str
) -> None:
    client = mcp_adapter.http_client_factory(auth=_RefreshingAuth(), oauth=oauth)

    async with client:
        try:
            response = await client.post(token_server.url, content=b"{}")
            result = "refreshed" if response.status_code == 200 else f"status {response.status_code}"
        except httpx2.HTTPStatusError:
            result = "raised"

    assert result == outcome


async def test_a_large_error_result_is_offloaded_like_a_large_success(server: _Server, tmp_path) -> None:
    """``isError`` results are offloaded like successes; a huge error body must not flood the context."""
    from abt.infra.io.workspace import agent_run_dir_var

    token = agent_run_dir_var.set(tmp_path)
    try:
        loader = _loader_for(server.url, retries=0)
        with patch("abt.runtime.effective_config.resolve_effective_mcp_settings", return_value=_effective(retries=0)):
            tools = {t.name: t for t in await loader.connect_and_load_async("srv")}
        message = await tools["big_boom"].ainvoke(_call("big_boom"))
    finally:
        agent_run_dir_var.reset(token)

    assert message.status == "error"  # LangChain still owns the status
    assert "OUTPUT OFFLOADED" in message.content[0]["text"]
    assert "e" * 6000 in next((tmp_path / "mcp_outputs").iterdir()).read_text()


# --- handshake era --------------------------------------------------------------------------------


def _source(**extra: object):
    return mcp_adapter.build_mcp_adapter({"transport": "http", "url": "https://x.example.com/mcp", **extra})


@pytest.mark.parametrize("classic", [False, True], ids=["modern", "classic"])
async def test_the_handshake_is_negotiated_on_every_connect_for_either_server_era(classic: bool) -> None:
    with _Server(classic=classic) as running:
        source = mcp_adapter.build_mcp_adapter({"transport": "http", "url": running.url})
        tools = {t.name: t for t in await source.list_tools()}
        probes_after_connect = running.probes
        messages = [await tools["add"].ainvoke(_call("add", a=i, b=3)) for i in range(3)]

    assert source.client.mode == "auto"
    assert running.probes - probes_after_connect == len(messages)  # nothing caches the negotiated era
    assert [(m.status, m.content[0]["text"]) for m in messages] == [
        ("success", "3"),
        ("success", "4"),
        ("success", "5"),
    ]


async def test_only_the_probe_is_exempt_other_400s_still_report_their_status() -> None:
    request = httpx2.Request("POST", "https://mcp.example.com/mcp", content=b'{"method": "tools/call"}')
    response = httpx2.Response(400, content=b"Bad Request", headers={"content-type": "text/plain"}, request=request)

    with pytest.raises(httpx2.HTTPStatusError):
        await mcp_adapter._raise_on_http_error(response)
