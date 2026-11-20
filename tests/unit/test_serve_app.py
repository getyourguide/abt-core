"""HTTP API for ``abt docs serve`` (Starlette app)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import stub_manifest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient

from abt.artifacts import write_manifest
from abt.artifacts.models import (
    ActivatesRef,
    ContextResource,
    McpResource,
    McpToolInfo,
    SkillResource,
)
from abt.profiles.models import ProfileTarget
from abt.serve.app import create_docs_app, run_docs_server
from abt.serve.conversation_store import ConversationStore
from abt.serve.routes import (
    _build_docs_system_prompt,
    _resolve_profile_for_serve,
    _sse_line,
    _sse_stream_agent_chat,
    _usage_token_counts,
)

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


@pytest.fixture(autouse=True)
def _clear_workspace_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def _write_minimal_docs_project(root: Path, *, with_manifest: bool = True) -> Path:
    (root / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    docs = root / "target" / "docs"
    docs.mkdir(parents=True)
    (docs / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    if with_manifest:
        man = stub_manifest(["demo"])
        write_manifest(man, root / "target" / "manifest.json")
    return root


def test_sse_line_bytes() -> None:
    raw = _sse_line("token", '{"t":"a"}')
    assert raw.startswith(b"event: token\n")
    assert b"data:" in raw


def test_usage_token_counts_dict_and_object() -> None:
    assert _usage_token_counts(None) == (0, 0)
    assert _usage_token_counts({"input_tokens": 3, "output_tokens": 7}) == (3, 7)
    assert _usage_token_counts(SimpleNamespace(input_tokens=2, output_tokens=4)) == (2, 4)


def test_build_docs_system_prompt_sections() -> None:
    man = stub_manifest(["lead", "sub"])
    lead = man.agents["lead"]
    new_lead = lead.model_copy(update={"activates": [ActivatesRef(name="sub")]})
    agents = dict(man.agents)
    agents["lead"] = new_lead
    sk = SkillResource(
        name="skill1",
        path="skills/x.md",
        source="local",
        description="Skill",
        keywords=["kw"],
    )
    mcp = McpResource(
        name="mcp1",
        transport="sse",
        url="http://localhost",
        tools=[McpToolInfo(name="tool_a")],
    )
    ctx = ContextResource(name="ctx1", provider="local", source="c.md", content="")
    man = man.model_copy(
        update={
            "agents": agents,
            "skills": [sk],
            "mcps": [mcp],
            "contexts": [ctx],
        },
    )
    text = _build_docs_system_prompt(man)
    assert "test-project" in text
    assert "**lead**" in text
    assert "calls: sub" in text
    assert "## Skills" in text
    assert "skill1" in text
    assert "[keywords: kw]" in text
    assert "## MCP Sources" in text
    assert "tool_a" in text
    assert "## Context Resources" in text
    assert "ctx1" in text


def test_favicon_and_health(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    client = TestClient(create_docs_app(root))
    assert client.get("/favicon.ico").status_code == 204
    assert client.get("/api/health").json() == {"ok": True, "chat": True}


@pytest.mark.parametrize("bind", ["127.0.0.1", "localhost", "::1"])
def test_loopback_bind_refuses_foreign_host_header_on_every_method(tmp_path: Path, bind: str) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root, host=bind), base_url="http://rebind.example:8080")

    assert c.get("/api/health").status_code == 403
    assert c.get("/").status_code == 403
    assert c.post("/api/conversations", json={}).status_code == 403


@pytest.mark.parametrize("host_header", ["localhost:8080", "127.0.0.1:8080", "[::1]:8080", "LOCALHOST"])
def test_loopback_bind_accepts_loopback_host_headers(tmp_path: Path, host_header: str) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root, host="127.0.0.1"), base_url="http://testserver")

    assert c.get("/api/health", headers={"Host": host_header}).status_code == 200


@pytest.mark.parametrize("bind", [None, "10.0.0.5", "::"])
def test_non_loopback_or_unset_bind_does_not_check_host(tmp_path: Path, bind: str | None) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root, host=bind), base_url="http://docs.internal.example")

    assert c.get("/api/health").status_code == 200


def test_every_response_carries_security_headers(tmp_path: Path) -> None:
    """Index, API, 404 and the Host-guard rejection all forbid framing (clickjacking the Approve button),
    MIME sniffing and referrer leaks, and confine the page to what it ships with."""
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root, host="127.0.0.1"), base_url="http://localhost:8080")
    rebound = TestClient(create_docs_app(root, host="127.0.0.1"), base_url="http://rebind.example:8080")

    for r in (c.get("/"), c.get("/api/health"), c.get("/nope"), rebound.get("/")):
        csp = r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp, r.url
        assert "default-src 'none'" in csp and "connect-src 'self'" in csp, r.url
        assert r.headers["x-frame-options"] == "DENY", r.url
        assert r.headers["x-content-type-options"] == "nosniff", r.url
        assert r.headers["referrer-policy"] == "no-referrer", r.url
        assert r.headers["cache-control"] == "no-store", r.url


def test_route_headers_cannot_weaken_or_duplicate_the_security_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SSE routes send ``Cache-Control: no-cache`` themselves, and a route could set a looser CSP."""
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    streamed = c.post("/api/chat/message", json={"message": "hi", "mode": "docs"})

    assert streamed.headers.get_list("cache-control") == ["no-store"]
    assert len(streamed.headers.get_list("content-security-policy")) == 1

    async def loose(request: object) -> JSONResponse:
        return JSONResponse({}, headers={"Content-Security-Policy": "default-src *", "Cache-Control": "max-age=600"})

    monkeypatch.setattr("abt.serve.routes._route_api_health", loose)
    r = TestClient(create_docs_app(root)).get("/api/health")

    assert r.headers.get_list("content-security-policy") == [r.headers["content-security-policy"]]
    assert "default-src 'none'" in r.headers["content-security-policy"]
    assert r.headers.get_list("cache-control") == ["no-store"]


def test_uncaught_error_response_carries_security_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Starlette's outermost error middleware builds the 500 itself, outside any ``Middleware``."""

    async def boom(request: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("abt.serve.routes._route_api_health", boom)
    root = _write_minimal_docs_project(tmp_path)
    r = TestClient(create_docs_app(root), raise_server_exceptions=False).get("/api/health")

    assert r.status_code == 500
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_index_404_without_file(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    client = TestClient(create_docs_app(tmp_path))
    r = client.get("/")
    assert r.status_code == 404


def test_index_ok(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    r = TestClient(create_docs_app(root)).get("/")
    assert r.status_code == 200
    assert "ok" in r.text


def test_api_agents_503_without_manifest(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path, with_manifest=False)
    r = TestClient(create_docs_app(root)).get("/api/agents")
    assert r.status_code == 503


def test_api_agents_lists_demo_agent(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    ja = c.get("/api/agents").json()
    assert ja["project_name"] == "test-project"
    assert any(a["name"] == "demo" for a in ja["agents"])


def test_conversations_create_unknown_mode_rejected(tmp_path: Path) -> None:
    """Conversation modes outside agent/docs are rejected with 400."""
    root = _write_minimal_docs_project(tmp_path)
    client = TestClient(create_docs_app(root))
    for bad_mode in ("workflow", "undefined"):
        r = client.post("/api/conversations", json={"agent_name": "demo", "mode": bad_mode})
        assert r.status_code == 400, f"expected 400 for mode={bad_mode!r}, got {r.status_code}"


def test_conversations_create_unknown_agent(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    r = TestClient(create_docs_app(root)).post(
        "/api/conversations",
        json={"agent_name": "nope", "mode": "agent"},
    )
    assert r.status_code == 400


def test_conversations_crud_and_message_errors(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    r = c.post("/api/conversations", json={"agent_name": "", "mode": "docs"})
    assert r.status_code == 200
    cid = r.json()["id"]
    assert r.json()["title"] == "Docs assistant"

    r2 = c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"})
    assert r2.status_code == 200
    assert r2.json()["title"] == "demo"

    listed = c.get("/api/conversations").json()["conversations"]
    assert len(listed) >= 2

    assert c.delete("/api/conversations/not-a-real-id").status_code == 404
    assert c.get("/api/conversations/not-a-real-id/history").status_code == 404

    assert c.post(f"/api/conversations/{cid}/message", json={"message": ""}).status_code == 400
    assert c.post("/api/conversations/fake/message", json={"message": "x"}).status_code == 404


def test_api_chat_message_stateless_docs_does_not_touch_chat_dir(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    chat_dir = root / "target" / "chat"
    c = TestClient(create_docs_app(root))

    async def _astream(_msgs: object):
        yield MagicMock(content="Z", usage_metadata=None)

    model = MagicMock()
    model.astream = _astream

    body = {
        "message": "hello",
        "history": [{"role": "user", "content": "prior"}],
        "mode": "docs",
        "agent_name": "",
    }
    with (
        patch("abt.profiles.load_profile", return_value=SimpleNamespace(model_id="m")),
        patch("abt.llm_providers.create_model", return_value=model),
    ):
        with c.stream("POST", "/api/chat/message", json=body) as r:
            assert r.status_code == 200
            b"".join(r.iter_bytes())
    assert not (chat_dir / "conversations.json").is_file()


def test_api_chat_message_rejects_non_list_history(tmp_path: Path) -> None:
    c = TestClient(create_docs_app(_write_minimal_docs_project(tmp_path)))
    r = c.post("/api/chat/message", json={"message": "x", "history": {}})
    assert r.status_code == 400


def test_api_chat_message_rejects_bad_history_role(tmp_path: Path) -> None:
    c = TestClient(create_docs_app(_write_minimal_docs_project(tmp_path)))
    r = c.post(
        "/api/chat/message",
        json={"message": "x", "history": [{"role": "system", "content": "y"}]},
    )
    assert r.status_code == 400


def test_api_chat_message_unknown_agent(tmp_path: Path) -> None:
    c = TestClient(create_docs_app(_write_minimal_docs_project(tmp_path)))
    r = c.post(
        "/api/chat/message",
        json={"message": "x", "history": [], "agent_name": "ghost", "mode": "agent"},
    )
    assert r.status_code == 400


def test_api_chat_message_agent_passes_thread_context(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    seen: dict[str, str] = {}

    async def _run(*_a: object, **kw: object) -> SimpleNamespace:
        ctx = kw.get("thread_context") or ""
        seen["ctx"] = ctx
        return SimpleNamespace(ok=True, text="ok", error="", input_tokens=0, output_tokens=0)

    with patch("abt.AgentBuildTool") as m_tool:
        inst = MagicMock()
        inst.run_by_name = AsyncMock(side_effect=_run)
        m_tool.return_value = inst
        c.post(
            "/api/chat/message",
            json={
                "message": "last",
                "history": [{"role": "user", "content": "first"}, {"role": "assistant", "content": "mid"}],
                "agent_name": "demo",
                "mode": "agent",
                "thread_id": "tid-1",
            },
        )
    assert "User: first" in seen["ctx"]
    assert "Assistant: mid" in seen["ctx"]


def test_message_unknown_agent_row_no_orphan_user_message(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    chat_root = root / "target" / "chat"
    row = asyncio.run(ConversationStore(chat_root).create("ghost", mode="agent"))
    c = TestClient(create_docs_app(root))
    r = c.post(f"/api/conversations/{row.id}/message", json={"message": "hello"})
    assert r.status_code == 400
    msgs = asyncio.run(ConversationStore(chat_root).load_messages(row.id))
    assert msgs == []


def test_docs_message_stream_success(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    cid = c.post("/api/conversations", json={"agent_name": "", "mode": "docs"}).json()["id"]

    async def _astream(_msgs: object):
        yield MagicMock(content="Hi", usage_metadata={"input_tokens": 5, "output_tokens": 3})
        yield MagicMock(content=[{"text": "!"}], usage_metadata=None)

    model = MagicMock()
    model.astream = _astream

    with (
        patch("abt.profiles.load_profile", return_value=SimpleNamespace(model_id="m")),
        patch("abt.llm_providers.create_model", return_value=model),
    ):
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "yo"}) as r:
            assert r.status_code == 200
            raw = b"".join(r.iter_bytes())
    assert b"event: token" in raw
    assert b"event: complete" in raw
    assert b"Hi" in raw
    hist = c.get(f"/api/conversations/{cid}/history").json()["messages"]
    assert len(hist) == 2
    assert hist[-1]["role"] == "assistant"
    assert hist[-1]["content"] == "Hi!"


def test_docs_message_stream_error_event(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    cid = c.post("/api/conversations", json={"agent_name": "", "mode": "docs"}).json()["id"]

    with (
        patch("abt.profiles.load_profile", return_value=SimpleNamespace(model_id="m")),
        patch("abt.llm_providers.create_model", side_effect=RuntimeError("no creds")),
    ):
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "yo"}) as r:
            raw = b"".join(r.iter_bytes())
    assert b"event: error" in raw


def test_agent_message_stream_with_mock_tool(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    cid = c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"}).json()["id"]

    async def _run(*_a: object, **kw: object) -> SimpleNamespace:
        sink = kw["output_sink"]
        sink.append_supervisor_token("tok")
        sink.append_progress_markdown("**p**")
        sink.begin_agent_span("sub", 0, 1)
        sink.end_agent_span("sub", elapsed_s=0.1, input_tokens=1, output_tokens=2, ok=True)
        sink.stop_stream("foot")
        return SimpleNamespace(ok=True, text="final", error="", input_tokens=9, output_tokens=8)

    with patch("abt.AgentBuildTool") as m_tool:
        inst = MagicMock()
        inst.run_by_name = AsyncMock(side_effect=_run)
        m_tool.return_value = inst
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "hi"}) as r:
            raw = b"".join(r.iter_bytes())

    assert b"event: token" in raw
    assert b"event: progress" in raw
    assert b"span_start" in raw
    assert b"span_end" in raw
    assert b"footnote" in raw
    assert b"complete" in raw


def test_agent_message_tool_raises_error_sse(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    cid = c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"}).json()["id"]

    with patch("abt.AgentBuildTool") as m_tool:
        inst = MagicMock()
        inst.run_by_name = AsyncMock(side_effect=RuntimeError("tool boom"))
        m_tool.return_value = inst
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "hi"}) as r:
            raw = b"".join(r.iter_bytes())
    assert b"event: error" in raw


# Joined at run time so no secret-shaped literal sits in the source for scanners to flag.
_LEAKED_TOKEN = "".join(("xoxb-", "1234567890-ABCDEFGHIJ"))


def test_agent_message_error_sse_masks_secrets_in_the_exception(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    cid = c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"}).json()["id"]

    with patch("abt.AgentBuildTool") as m_tool:
        inst = MagicMock()
        inst.run_by_name = AsyncMock(side_effect=RuntimeError(f"slack rejected {_LEAKED_TOKEN}"))
        m_tool.return_value = inst
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "hi"}) as r:
            raw = b"".join(r.iter_bytes())
    assert b"event: error" in raw
    assert _LEAKED_TOKEN.encode() not in raw
    assert b"slack rejected" in raw


def test_docs_chat_error_sse_masks_secrets_in_the_exception(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    pt = ProfileTarget(type="openai", model_id="inline-model", region="")
    c = TestClient(create_docs_app(root, profile=pt))
    cid = c.post("/api/conversations", json={"agent_name": "", "mode": "docs"}).json()["id"]

    async def _astream(_msgs: object):
        raise RuntimeError(f"401 for Authorization: Bearer {_LEAKED_TOKEN}")
        yield

    model = MagicMock()
    model.astream = _astream
    with patch("abt.llm_providers.create_model", return_value=model):
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "yo"}) as r:
            raw = b"".join(r.iter_bytes())
    assert b"event: error" in raw
    assert _LEAKED_TOKEN.encode() not in raw


def test_resolve_profile_for_serve_inline_none_uses_load_profile(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    fake = SimpleNamespace(model_id="m")
    with patch("abt.profiles.load_profile", return_value=fake) as lp:
        out = _resolve_profile_for_serve(
            root,
            target=None,
            profiles_dir=None,
            inline=None,
        )
    assert out is fake
    lp.assert_called_once()


def test_docs_stream_with_profile_target_skips_yaml_loader(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    pt = ProfileTarget(type="openai", model_id="inline-model", region="")
    c = TestClient(create_docs_app(root, profile=pt))
    cid = c.post("/api/conversations", json={"agent_name": "", "mode": "docs"}).json()["id"]

    async def _astream(_msgs: object):
        yield MagicMock(content="ok", usage_metadata=None)

    model = MagicMock()
    model.astream = _astream

    with patch("abt.profiles.load_profile") as lp:
        with patch("abt.profiles.load_profile_from_dict") as lfd:
            with patch("abt.llm_providers.create_model", return_value=model) as cm:
                with c.stream(
                    "POST",
                    f"/api/conversations/{cid}/message",
                    json={"message": "yo"},
                ) as r:
                    assert r.status_code == 200
                    b"".join(r.iter_bytes())
    lp.assert_not_called()
    lfd.assert_not_called()
    assert cm.call_args is not None
    assert cm.call_args[0][0] is pt


def test_docs_stream_with_profile_dict_uses_load_profile_from_dict(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    block = {"type": "openai", "model_id": "dict-model", "region": ""}
    resolved = ProfileTarget(type="openai", model_id="dict-model", region="")
    c = TestClient(create_docs_app(root, profile=block))
    cid = c.post("/api/conversations", json={"agent_name": "", "mode": "docs"}).json()["id"]

    async def _astream(_msgs: object):
        yield MagicMock(content="x", usage_metadata=None)

    model = MagicMock()
    model.astream = _astream

    with patch("abt.profiles.load_profile") as lp:
        with patch(
            "abt.profiles.load_profile_from_dict",
            return_value=resolved,
        ) as lfd:
            with patch("abt.llm_providers.create_model", return_value=model):
                with c.stream(
                    "POST",
                    f"/api/conversations/{cid}/message",
                    json={"message": "yo"},
                ) as r:
                    b"".join(r.iter_bytes())
    lp.assert_not_called()
    lfd.assert_called_once()
    assert lfd.call_args[0][0] == block
    assert lfd.call_args[1].get("publish_env") is True


def test_agent_chat_passes_inline_profile_to_agent_build_tool(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    pt = ProfileTarget(type="openai", model_id="agent-inline", region="")
    c = TestClient(create_docs_app(root, profile=pt))
    cid = c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"}).json()["id"]

    async def _run(*_a: object, **kw: object) -> SimpleNamespace:
        return SimpleNamespace(ok=True, text="x", error="", input_tokens=0, output_tokens=0)

    with patch("abt.AgentBuildTool") as m_tool:
        inst = MagicMock()
        inst.run_by_name = AsyncMock(side_effect=_run)
        m_tool.return_value = inst
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "hi"}) as r:
            b"".join(r.iter_bytes())
    assert m_tool.call_args is not None
    assert m_tool.call_args.kwargs["profile"] is pt


def test_create_docs_app_state_profile_defaults_to_none(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    app = create_docs_app(root)
    assert app.state.profile is None


def test_create_docs_app_state_profile_roundtrip(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    pt = ProfileTarget(type="openai", model_id="state-test", region="")
    app = create_docs_app(root, profile=pt)
    assert app.state.profile is pt


def test_resolve_profile_for_serve_profile_target_publishes_env(tmp_path: Path) -> None:
    pt = ProfileTarget(
        type="openai",
        model_id="x",
        region="",
        env={"ABT_SERVE_TEST_ENV_MARKER": "1"},
    )
    with patch("abt.profiles._publish_env") as pub:
        out = _resolve_profile_for_serve(
            tmp_path,
            target=None,
            profiles_dir=None,
            inline=pt,
        )
    assert out is pt
    pub.assert_called_once_with(pt.env)


def test_run_docs_server_forwards_profile_to_create_docs_app(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    pt = ProfileTarget(type="openai", model_id="srv-forward", region="")

    with (
        patch("abt.serve.routes.create_docs_app") as mock_create,
        patch("abt.serve.routes._probe_bind"),
        patch("uvicorn.Config") as mock_cfg,
        patch("uvicorn.Server") as mock_srv_cls,
    ):
        app_stub = MagicMock()
        mock_create.return_value = app_stub
        server_inst = MagicMock()
        server_inst.serve = AsyncMock()
        mock_srv_cls.return_value = server_inst

        asyncio.run(
            run_docs_server(
                root,
                host="127.0.0.1",
                port=37654,
                profile=pt,
            ),
        )

    mock_create.assert_called_once_with(
        root,
        target=None,
        profiles_dir=None,
        profile=pt,
        host="127.0.0.1",
    )
    mock_cfg.assert_called_once()
    assert mock_cfg.call_args[0][0] is app_stub
    server_inst.serve.assert_awaited_once()


def test_agent_chat_passes_none_profile_when_not_configured(tmp_path: Path) -> None:
    root = _write_minimal_docs_project(tmp_path)
    c = TestClient(create_docs_app(root))
    cid = c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"}).json()["id"]

    async def _run(*_a: object, **kw: object) -> SimpleNamespace:
        return SimpleNamespace(ok=True, text="x", error="", input_tokens=0, output_tokens=0)

    with patch("abt.AgentBuildTool") as m_tool:
        inst = MagicMock()
        inst.run_by_name = AsyncMock(side_effect=_run)
        m_tool.return_value = inst
        with c.stream("POST", f"/api/conversations/{cid}/message", json={"message": "hi"}) as r:
            b"".join(r.iter_bytes())
    assert m_tool.call_args.kwargs.get("profile") is None


class TestCrossSiteRequestGuard:
    """State-changing /api calls must not be forgeable by another site in the user's browser."""

    def _client(self, tmp_path: Path) -> TestClient:
        return TestClient(create_docs_app(_write_minimal_docs_project(tmp_path)))

    def test_text_plain_post_is_rejected(self, tmp_path: Path) -> None:
        c = self._client(tmp_path)
        r = c.post(
            "/api/conversations",
            content=b'{"agent_name": "", "mode": "docs"}',
            headers={"Content-Type": "text/plain"},
        )
        assert r.status_code == 415
        assert c.get("/api/conversations").json()["conversations"] == []

    def test_cross_origin_post_is_rejected(self, tmp_path: Path) -> None:
        c = self._client(tmp_path)
        r = c.post(
            "/api/conversations",
            json={"agent_name": "", "mode": "docs"},
            headers={"Origin": "https://evil.example"},
        )
        assert r.status_code == 403

    def test_cross_site_fetch_metadata_is_rejected(self, tmp_path: Path) -> None:
        c = self._client(tmp_path)
        r = c.delete("/api/conversations/x", headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403

    def test_same_origin_json_post_is_allowed(self, tmp_path: Path) -> None:
        c = self._client(tmp_path)
        r = c.post(
            "/api/conversations",
            json={"agent_name": "", "mode": "docs"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        )
        assert r.status_code == 200

    def test_origin_matching_forwarded_host_is_allowed_behind_a_proxy(self, tmp_path: Path) -> None:
        """A reverse proxy rewrites Host to the upstream; the browser's host arrives in X-Forwarded-Host."""
        c = self._client(tmp_path)
        r = c.post(
            "/api/conversations",
            json={"agent_name": "", "mode": "docs"},
            headers={"Origin": "https://docs.example.com", "X-Forwarded-Host": "docs.example.com, internal-lb"},
        )
        assert r.status_code == 200

    def test_origin_matching_only_a_later_forwarded_hop_is_rejected(self, tmp_path: Path) -> None:
        c = self._client(tmp_path)
        r = c.post(
            "/api/conversations",
            json={"agent_name": "", "mode": "docs"},
            headers={"Origin": "https://evil.example", "X-Forwarded-Host": "docs.example.com, evil.example"},
        )
        assert r.status_code == 403


class TestSteeringBusyThread:
    """A message posted to a thread whose agent run is in flight reaches that run instead of starting a second."""

    BODY = {
        "message": "why did signups drop?",
        "history": [],
        "agent_name": "demo",
        "mode": "agent",
        "thread_id": "t-1",
    }

    @staticmethod
    async def _post_while_running(app: Any, *, drain: bool) -> tuple[Any, Any, list[str], MagicMock]:
        import httpx

        from abt.contracts.steering import steering_scope

        started, release = asyncio.Event(), asyncio.Event()
        delivered: list[str] = []

        async def _run(*_a: object, **kw: object) -> SimpleNamespace:
            thread = str(kw["thread_id"])
            with steering_scope(thread) as channel:
                assert channel is not None
                started.set()
                await release.wait()
                if drain:
                    delivered.extend(m.text for m in channel.drain(thread))
            return SimpleNamespace(ok=True, text="done", error="", input_tokens=0, output_tokens=0)

        with patch("abt.AgentBuildTool") as m_tool:
            inst = MagicMock()
            inst.run_by_name = AsyncMock(side_effect=_run)
            m_tool.return_value = inst
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
                first = asyncio.create_task(c.post("/api/chat/message", json=TestSteeringBusyThread.BODY))
                await started.wait()
                second = await c.post(
                    "/api/chat/message", json={**TestSteeringBusyThread.BODY, "message": "found it myself"}
                )
                release.set()
                return await first, second, delivered, inst

    async def test_the_message_is_delivered_to_the_running_agent(self, tmp_path: Path) -> None:
        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        first, second, delivered, inst = await self._post_while_running(app, drain=True)

        assert second.status_code == 202
        assert second.json() == {"status": "steered"}
        assert delivered == ["found it myself"]
        assert inst.run_by_name.await_count == 1
        assert b"event: steer_undelivered" not in first.content
        assert app.state.live_streams == {}

    async def test_a_message_the_run_never_read_is_reported_on_its_stream(self, tmp_path: Path) -> None:
        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        first, second, _delivered, _inst = await self._post_while_running(app, drain=False)

        assert second.status_code == 202
        assert b"event: steer_undelivered" in first.content
        assert b"found it myself" in first.content

    async def test_a_message_the_run_never_read_from_another_thread_is_reported_on_its_stream(
        self, tmp_path: Path
    ) -> None:
        import httpx

        from abt.contracts.steering import steering_scope

        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        started, release = asyncio.Event(), asyncio.Event()
        closed_off_loop = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def _run(*_a: object, **kw: object) -> SimpleNamespace:
            def end_run_on_a_worker_thread(thread: str) -> None:
                with steering_scope(thread):
                    loop.call_soon_threadsafe(started.set)
                    asyncio.run_coroutine_threadsafe(release.wait(), loop).result()

            await asyncio.to_thread(end_run_on_a_worker_thread, str(kw["thread_id"]))
            closed_off_loop.set()
            return SimpleNamespace(ok=True, text="done", error="", input_tokens=0, output_tokens=0)

        with patch("abt.AgentBuildTool") as m_tool:
            inst = MagicMock()
            inst.run_by_name = AsyncMock(side_effect=_run)
            m_tool.return_value = inst
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                first_task = asyncio.create_task(client.post("/api/chat/message", json=self.BODY))
                await asyncio.wait_for(started.wait(), 5)
                second = await client.post("/api/chat/message", json={**self.BODY, "message": "found it myself"})
                release.set()
                first = await asyncio.wait_for(first_task, 5)

        assert second.status_code == 202
        assert b"event: steer_undelivered" in first.content
        assert b"found it myself" in first.content

    async def test_a_message_sent_while_the_run_is_starting_waits_for_it_to_open(self, tmp_path: Path) -> None:
        import httpx

        from abt.contracts.steering import steering_scope

        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        listed, release = asyncio.Event(), asyncio.Event()
        runs: list[str] = []

        async def _run(*_a: object, **kw: object) -> SimpleNamespace:
            thread = str(kw["thread_id"])
            runs.append(thread)
            listed.set()
            await asyncio.sleep(0.3)  # loading the agent: listed as running, not yet open to messages
            with steering_scope(thread):
                await release.wait()
            return SimpleNamespace(ok=True, text="done", error="", input_tokens=0, output_tokens=0)

        with patch("abt.AgentBuildTool") as m_tool:
            inst = MagicMock()
            inst.run_by_name = AsyncMock(side_effect=_run)
            m_tool.return_value = inst
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                first_task = asyncio.create_task(client.post("/api/chat/message", json=self.BODY))
                await asyncio.wait_for(listed.wait(), 5)
                second = await client.post("/api/chat/message", json={**self.BODY, "message": "hurry"})
                release.set()
                await asyncio.wait_for(first_task, 5)

        assert second.status_code == 202
        assert len(runs) == 1

    def test_an_idle_thread_starts_a_run(self, tmp_path: Path) -> None:
        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        c = TestClient(app)

        async def _run(*_a: object, **_kw: object) -> SimpleNamespace:
            return SimpleNamespace(ok=True, text="ok", error="", input_tokens=0, output_tokens=0)

        with patch("abt.AgentBuildTool") as m_tool:
            inst = MagicMock()
            inst.run_by_name = AsyncMock(side_effect=_run)
            m_tool.return_value = inst
            r = c.post("/api/chat/message", json=self.BODY)

        assert r.status_code == 200
        assert b"event: complete" in r.content

    @staticmethod
    async def _stored_after_steering(tmp_path: Path, *, drain: bool) -> list[str]:
        """Contents of the user messages stored for a conversation whose second message was steered."""
        import httpx

        from abt.contracts.steering import steering_scope

        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        started, release = asyncio.Event(), asyncio.Event()

        async def _run(*_a: object, **kw: object) -> SimpleNamespace:
            thread = str(kw["thread_id"])
            with steering_scope(thread) as channel:
                assert channel is not None
                started.set()
                await release.wait()
                if drain:
                    channel.drain(thread)
            return SimpleNamespace(ok=True, text="done", error="", input_tokens=0, output_tokens=0)

        with patch("abt.AgentBuildTool") as m_tool:
            inst = MagicMock()
            inst.run_by_name = AsyncMock(side_effect=_run)
            m_tool.return_value = inst
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
                conv_id = (await c.post("/api/conversations", json={"agent_name": "demo", "mode": "agent"})).json()[
                    "id"
                ]
                first = asyncio.create_task(c.post(f"/api/conversations/{conv_id}/message", json={"message": "first"}))
                await started.wait()
                second = await c.post(f"/api/conversations/{conv_id}/message", json={"message": "second"})
                assert second.status_code == 202
                release.set()
                await first
                await asyncio.sleep(0.05)
                history = (await c.get(f"/api/conversations/{conv_id}/history")).json()["messages"]
        return [m["content"] for m in history if m["role"] == "user"]

    async def test_a_steered_message_is_stored_once_the_agent_has_read_it(self, tmp_path: Path) -> None:
        assert await self._stored_after_steering(tmp_path, drain=True) == ["first", "second"]

    async def test_a_steered_message_the_agent_never_read_is_not_stored_so_resending_it_is_not_a_duplicate(
        self, tmp_path: Path
    ) -> None:
        assert await self._stored_after_steering(tmp_path, drain=False) == ["first"]

    async def test_an_app_without_live_streams_still_starts_a_run(self, tmp_path: Path) -> None:
        import httpx

        app = create_docs_app(_write_minimal_docs_project(tmp_path))
        del app.state.live_streams

        async def _run(*_a: object, **_kw: object) -> SimpleNamespace:
            return SimpleNamespace(ok=True, text="ok", error="", input_tokens=0, output_tokens=0)

        with patch("abt.AgentBuildTool") as m_tool:
            inst = MagicMock()
            inst.run_by_name = AsyncMock(side_effect=_run)
            m_tool.return_value = inst
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
                r = await c.post("/api/chat/message", json=self.BODY)

        assert r.status_code == 200

    async def test_a_request_refused_for_a_pending_confirmation_leaves_the_running_stream_listed(self) -> None:
        first_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        live_streams = {"t-1": first_queue}

        events = [
            chunk
            async for chunk in _sse_stream_agent_chat(
                root=Path("."),
                manifest=None,
                target=None,
                profiles_dir=None,
                inline_profile=None,
                agent_name="demo",
                user_message="again",
                thread_context="",
                thread_id="t-1",
                confirmation_gates={"t-1": MagicMock()},
                live_streams=live_streams,
            )
        ]

        assert b"event: error" in b"".join(events)
        assert live_streams == {"t-1": first_queue}


def test_a_failed_span_end_event_carries_a_redacted_error() -> None:
    from abt.serve.sse_sink import SSEStreamSink

    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    leaked = "xoxb-1234567890-ABCDEFGHIJ"
    SSEStreamSink(queue).end_agent_span("a", ok=False, error=f"slack rejected {leaked}")

    event, payload = queue.get_nowait()
    assert event == "span_end"
    assert leaked not in payload["error"]
    assert "slack rejected" in payload["error"]
