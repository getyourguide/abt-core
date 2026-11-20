"""Tests for :mod:`abt.llm_providers` model_kwargs / temperature handling."""

from __future__ import annotations

import copy

import pytest

from abt.llm_providers import MODEL_PROVIDERS, create_model
from abt.profiles import ProfileTarget


def _profile(**overrides: object) -> ProfileTarget:
    base = {
        "model_id": "openai:gpt-4.1-mini",
        "max_tokens": 4096,
    }
    base.update(overrides)
    # ``type`` is not a profile field; tolerate it in overrides for brevity.
    base.pop("type", None)
    return ProfileTarget.model_validate(base)


def test_model_kwargs_omits_temperature_when_unset() -> None:
    profile = _profile()
    kwargs = profile.to_model_kwargs()
    assert "temperature" not in kwargs
    assert kwargs["max_tokens"] == 4096


def test_model_kwargs_includes_profile_temperature_when_set() -> None:
    profile = _profile(temperature=0.7)
    kwargs = profile.to_model_kwargs()
    assert kwargs["temperature"] == 0.7


def test_model_kwargs_extra_overrides_profile_temperature() -> None:
    profile = _profile(temperature=0.3)
    kwargs = profile.to_model_kwargs({"temperature": 0.9})
    assert kwargs["temperature"] == 0.9


def test_create_model_omits_temperature_when_unset() -> None:
    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    received = {}

    def _factory(profile, *, model_id, extra_model_kwargs=None):
        received["extra_model_kwargs"] = extra_model_kwargs
        return "model"

    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = _factory
        create_model(profile)
        assert received["extra_model_kwargs"] is None
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_create_model_forwards_temperature_via_extra_model_kwargs() -> None:
    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")

    def _factory(profile, *, model_id, extra_model_kwargs=None):
        return extra_model_kwargs

    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = _factory
        result = create_model(profile, extra_model_kwargs={"temperature": 0.7})
        assert result["temperature"] == 0.7
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_profile_without_temperature_field_resolves_to_none() -> None:
    profile = _profile()
    assert profile.temperature is None


def _capture_bedrock_factory(received: dict) -> object:
    def _factory(profile, *, model_id, extra_model_kwargs=None):
        received["model_id"] = model_id
        return "model"

    return _factory


def test_bedrock_converse_prefix_strips_to_native_factory() -> None:
    """``bedrock_converse:<id>`` resolves to the native bedrock_converse factory with
    the prefix stripped — not passed literally (which Bedrock rejects)."""
    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    received: dict = {}
    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = _capture_bedrock_factory(received)
        create_model(profile, model_id="bedrock_converse:eu.anthropic.claude-sonnet-4-6")
        assert received["model_id"] == "eu.anthropic.claude-sonnet-4-6"
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_version_colon_id_keeps_colon_when_prefixed() -> None:
    """A Bedrock version id (``...-v1:0``) must be provider-prefixed; the version
    colon is preserved in the model id passed to the factory."""
    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    received: dict = {}
    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = _capture_bedrock_factory(received)
        create_model(profile, model_id="bedrock_converse:eu.anthropic.claude-sonnet-4-20250514-v1:0")
        assert received["model_id"] == "eu.anthropic.claude-sonnet-4-20250514-v1:0"
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_bare_model_id_without_prefix_raises_abt_hint() -> None:
    """A model id with no ``provider:`` prefix at all gets an abt-specific error that
    names the native prefixes (clearer than LangChain's API-kwarg message)."""
    import pytest

    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    with pytest.raises(ValueError, match="has no provider prefix"):
        create_model(profile, model_id="eu.anthropic.claude-sonnet-4-6")


def test_provider_prefix_with_empty_model_raises() -> None:
    """A prefix with no model after it (``bedrock_converse:``) is a config error,
    caught before constructing a chat model with an empty model id."""
    import pytest

    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    for bad in ("bedrock_converse:", "openai: ", "groq:"):
        with pytest.raises(ValueError, match="has a provider prefix but no model"):
            create_model(profile, model_id=bad)


def test_langchain_provider_prefix_delegates_to_init_chat_model(monkeypatch) -> None:
    """A provider prefix with no abt-native factory (groq) is handed whole to
    init_chat_model — LangChain owns resolution/validation. Deterministic: the test
    stubs init_chat_model, so it does not depend on which LangChain extras are installed."""
    import langchain.chat_models as lc

    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    captured: dict = {}

    def fake_init(model, **kwargs):
        captured["model"] = model
        return "lc-model"

    monkeypatch.setattr(lc, "init_chat_model", fake_init)
    result = create_model(profile, model_id="groq:llama-3.1-8b")
    assert result == "lc-model"
    assert captured["model"] == "groq:llama-3.1-8b"


def test_non_native_prefix_is_delegated_to_langchain(monkeypatch) -> None:
    """Any prefix without an abt-native factory is handed whole to init_chat_model;
    LangChain owns resolution (and the error for an unknown provider)."""
    import langchain.chat_models as lc

    captured: dict = {}

    def fake_init(model, **kwargs):
        captured["model"] = model
        return "lc-model"

    monkeypatch.setattr(lc, "init_chat_model", fake_init)

    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    assert create_model(profile, model_id="notaprovider:foo") == "lc-model"
    assert captured["model"] == "notaprovider:foo"


def test_delegated_bare_id_is_passed_verbatim(monkeypatch) -> None:
    """A delegated id with no provider rewrite keeps its exact casing and colons
    (version ids, ARNs) — the original string, not a normalized reconstruction."""
    import langchain.chat_models as lc

    captured: dict = {}

    def fake_init(model, **kwargs):
        captured["model"] = model
        return "lc"

    monkeypatch.setattr(lc, "init_chat_model", fake_init)
    profile = _profile(model_id="bedrock_converse:m", region="us-east-1")
    arn = "arn:aws:bedrock:eu-central-1::foundation-model/Anthropic.Claude-V1:0"
    create_model(profile, model_id=arn)
    assert captured["model"] == arn  # case + every colon preserved


def test_named_provider_alias_to_non_native_delegates_resolved_id(monkeypatch) -> None:
    """A profile.providers alias (``myprov`` → type ``groq``) that resolves to a
    non-native provider must delegate the *rewritten* id (``groq:…``), not the raw
    alias prefix LangChain would not understand."""
    import langchain.chat_models as lc

    from abt.profiles.models import ProfileTarget, ProviderConfig

    captured: dict = {}

    def fake_init(model, **kwargs):
        captured["model"] = model
        return "lc"

    monkeypatch.setattr(lc, "init_chat_model", fake_init)

    profile = ProfileTarget(
        model_id="bedrock_converse:m",
        providers={"myprov": ProviderConfig(type="groq", region="")},
    )
    assert create_model(profile, model_id="myprov:llama-3.1-8b") == "lc"
    assert captured["model"] == "groq:llama-3.1-8b"


def test_anthropic_factory_forwards_base_url(monkeypatch) -> None:
    """``credentials.anthropic.base_url`` must reach ChatAnthropic, same as the
    openai factory already does — needed to route through an Anthropic-compatible
    gateway (e.g. Bifrost) instead of api.anthropic.com."""
    import sys
    import types

    captured: dict = {}

    class FakeChatAnthropic:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    fake_mod = types.ModuleType("langchain_anthropic")
    fake_mod.ChatAnthropic = FakeChatAnthropic
    monkeypatch.setitem(sys.modules, "langchain_anthropic", fake_mod)
    profile = _profile(
        model_id="anthropic:claude-sonnet-4-6",
        credentials={"anthropic": {"api_key": "sk-bf-test", "base_url": "https://gateway.example/anthropic"}},
    )
    create_model(profile, model_id="anthropic:claude-sonnet-4-6")
    assert captured["base_url"] == "https://gateway.example/anthropic"
    assert captured["api_key"] == "sk-bf-test"


def _mock_completion_response(role: object) -> dict:
    return {
        "id": "chatcmpl-x",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-5.6-luna",
        "choices": [{"index": 0, "message": {"role": role, "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _invoke_via_mock_transport(role: object) -> str:
    """Round-trips through a real ``create_model(...).invoke(...)`` call.

    A real completion response is the SDK's typed ``ChatCompletion``, not a plain dict --
    a mocked transport is what exercises that actual code path (see the dict-only test
    below for the code path a dict response takes instead). ``langchain-openai`` (and the
    ``openai``/``httpx2`` packages it pulls in) is an optional extra, not installed in every
    CI job -- skip rather than fail where it's absent (see test_prompt_builder.py).
    """
    import json

    pytest.importorskip("langchain_openai")
    pytest.importorskip("httpx2")
    import httpx2
    from langchain_core.messages import HumanMessage

    body = json.dumps(_mock_completion_response(role)).encode()
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, content=body))
    profile = _profile(model_id="openai:gpt-5.6-luna", credentials={"openai": {"api_key": "sk-test"}})
    model = create_model(
        profile,
        model_id="openai:gpt-5.6-luna",
        extra_model_kwargs={"http_client": httpx2.Client(transport=transport)},
    )
    return model.invoke([HumanMessage(content="ping")]).content


def test_openai_factory_repairs_null_role_on_real_invoke() -> None:
    """Bifrost fronting some models (e.g. gpt-5.6-luna) has been observed returning a
    non-streaming completion whose message has ``role: null``. langchain_openai's own
    message parsing raises a pydantic ValidationError on that (it falls back to a generic
    ``ChatMessage(role=...)``, which requires a string). The openai factory's model must
    default that to "assistant" so a run doesn't crash on an otherwise-valid completion."""
    assert _invoke_via_mock_transport(None) == "hi"


def test_openai_factory_leaves_normal_role_untouched_on_real_invoke() -> None:
    assert _invoke_via_mock_transport("assistant") == "hi"


def test_openai_factory_repairs_null_role_in_dict_response() -> None:
    """Some call paths (e.g. the Responses API) hand ``_create_chat_result`` a plain dict
    rather than the SDK's typed ``ChatCompletion``; that branch needs its own coverage."""
    pytest.importorskip("langchain_openai")
    from langchain_openai import ChatOpenAI

    from abt.llm_providers import _ensure_role_repair

    _ensure_role_repair(ChatOpenAI)
    model = ChatOpenAI(model="gpt-5.6-luna", api_key="sk-test", base_url="https://gateway.example/openai")
    result = model._create_chat_result(_mock_completion_response(None))
    assert result.generations[0].message.content == "hi"


def test_openai_factory_returns_unmodified_chat_openai_class() -> None:
    """The factory patches ``_create_chat_result`` in place rather than subclassing, so
    ``lc_id()`` (and anything keyed off it, e.g. Braintrust's span naming) still reads
    ``ChatOpenAI`` -- not some dynamically generated subclass name."""
    pytest.importorskip("langchain_openai")
    from langchain_openai import ChatOpenAI

    profile = _profile(model_id="openai:gpt-5.6-luna", credentials={"openai": {"api_key": "sk-test"}})
    model = create_model(profile, model_id="openai:gpt-5.6-luna")
    assert type(model) is ChatOpenAI
    assert model.lc_id() == ChatOpenAI.lc_id()


# --- bedrock_converse: a tool choice the model rejects --------------------------------


def _converse_response(tool_name: str, args: dict[str, object]) -> dict:
    return {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"toolUse": {"toolUseId": "t1", "name": tool_name, "input": args}}],
            }
        },
        "stopReason": "tool_use",
        "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        "metrics": {"latencyMs": 1},
    }


class _FakeBedrockClient:
    """Stands in for the boto3 ``bedrock-runtime`` client: records each request, answers with a tool call."""

    def __init__(self, tool_name: str = "Answer", args: dict[str, object] | None = None) -> None:
        self.requests: list[dict] = []
        self._response = _converse_response(tool_name, args or {"summary": "Paris"})

    def converse(self, **kwargs: object) -> dict:
        self.requests.append(kwargs)
        return copy.deepcopy(self._response)  # langchain-aws consumes the dict it is handed

    @property
    def tool_choices(self) -> list[object]:
        return [(r.get("toolConfig") or {}).get("toolChoice") for r in self.requests]


def _bedrock_model(model_id: str, client: _FakeBedrockClient, **overrides: object):
    """The real factory and class, with the fake client handed in at construction: ``ChatBedrockConverse`` builds
    its boto3 clients (and resolves AWS credentials and profiles) on init unless given them, which would tie
    these tests to the host's AWS configuration."""
    pytest.importorskip("langchain_aws")
    profile = _profile(model_id=f"bedrock_converse:{model_id}", region="eu-central-1", **overrides)
    return create_model(
        profile,
        model_id=f"bedrock_converse:{model_id}",
        extra_model_kwargs={"client": client, "bedrock_client": client},
    )


def _answer_through_tool_strategy(model: object) -> object:
    """The call abt makes for an ``output_schema`` agent: LangChain's ToolStrategy loop, unmodified."""
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ToolStrategy
    from pydantic import BaseModel

    class Answer(BaseModel):
        summary: str

    agent = create_agent(model=model, tools=[], response_format=ToolStrategy(Answer))
    return agent.invoke({"messages": [("user", "capital of France?")]})["structured_response"]


@pytest.mark.parametrize(
    ("model_id", "sent"),
    [
        pytest.param("eu.anthropic.claude-sonnet-5-5", {"auto": {}}, id="sonnet-5-5-rejects-forced"),
        pytest.param("eu.anthropic.claude-opus-5-5", {"auto": {}}, id="opus-5-5-rejects-forced"),
        pytest.param("eu.anthropic.claude-haiku-5-5", {"any": {}}, id="haiku-5-5-accepts-forced"),
        pytest.param("eu.anthropic.claude-sonnet-4-6", {"any": {}}, id="sonnet-4-6-accepts-forced"),
        pytest.param("eu.amazon.nova-lite-v1:0", {"any": {}}, id="nova-accepts-forced"),
        pytest.param("mistral.mistral-large-2407-v1:0", {"any": {}}, id="mistral-large-accepts-any"),
        pytest.param("meta.llama3-1-70b-instruct-v1:0", {"auto": {}}, id="llama-3-1-takes-auto-only"),
        pytest.param("eu.meta.llama3-2-3b-instruct-v1:0", None, id="llama-3-2-takes-no-tool-choice"),
    ],
)
def test_structured_output_request_carries_a_tool_choice_the_model_accepts(
    model_id: str, sent: dict[str, dict] | None
) -> None:
    """The ``output_schema`` tool is bound with ``tool_choice="any"``; Sonnet/Opus 5.5 answer that with a
    ``ValidationException``. What reaches Bedrock must be what the model declares it takes."""
    client = _FakeBedrockClient()

    result = _answer_through_tool_strategy(_bedrock_model(model_id, client))

    assert result.summary == "Paris"
    assert client.tool_choices == [sent]


def test_extended_thinking_still_downgrades_to_auto() -> None:
    """langchain-aws downgraded for thinking-enabled Claude on its own, with a warning; the result is unchanged."""
    client = _FakeBedrockClient()
    model = _bedrock_model(
        "eu.anthropic.claude-haiku-4-5-20251001-v1:0",
        client,
        model_kwargs={"additional_model_request_fields": {"thinking": {"type": "enabled", "budget_tokens": 2000}}},
    )

    _answer_through_tool_strategy(model)

    assert client.tool_choices == [{"auto": {}}]


def test_an_explicitly_named_tool_is_degraded_too() -> None:
    client = _FakeBedrockClient(tool_name="lookup", args={})
    model = _bedrock_model("eu.anthropic.claude-sonnet-5-5", client)
    from langchain_core.tools import tool

    @tool
    def lookup() -> str:
        """Look something up."""
        return "x"

    model.bind_tools([lookup], tool_choice="lookup").invoke("go")
    model.bind_tools([lookup], tool_choice={"tool": {"name": "lookup"}}).invoke("go")

    assert client.tool_choices == [{"auto": {}}, {"auto": {}}]


@pytest.mark.parametrize(
    ("supported", "tool_choice", "expected"),
    [
        pytest.param(("auto", "any", "tool"), "any", "any", id="accepted-as-is"),
        pytest.param(("auto", "any", "tool"), {"tool": {"name": "t"}}, {"tool": {"name": "t"}}, id="accepted-dict"),
        pytest.param(("auto",), "any", "auto", id="any-unsupported-falls-to-auto"),
        pytest.param(("auto",), {"any": {}}, "auto", id="any-dict-unsupported"),
        pytest.param(("auto",), "my_tool", "auto", id="named-tool-unsupported"),
        pytest.param(("auto", "any"), "my_tool", "auto", id="mistral-has-any-not-tool"),
        pytest.param((), "any", None, id="no-tool-choice-at-all"),
        pytest.param((), "auto", None, id="auto-unsupported-too"),
        pytest.param(None, "any", "any", id="unknown-model-left-alone"),
        pytest.param(("auto",), None, None, id="no-choice-requested"),
        pytest.param(("auto",), {}, {}, id="empty-choice-requested"),
    ],
)
def test_accepted_tool_choice(supported: object, tool_choice: object, expected: object) -> None:
    from abt.llm_providers import _accepted_tool_choice

    assert _accepted_tool_choice(supported, tool_choice) == expected


def test_bedrock_factory_returns_unmodified_chat_bedrock_class() -> None:
    """Patched in place, not subclassed: ``lc_id()`` (tracing span names) still reads ``ChatBedrockConverse``."""
    pytest.importorskip("langchain_aws")
    from langchain_aws import ChatBedrockConverse

    model = _bedrock_model("eu.anthropic.claude-sonnet-5-5", _FakeBedrockClient())

    assert type(model) is ChatBedrockConverse
    assert model.lc_id() == ChatBedrockConverse.lc_id()


def test_tool_choice_fallback_is_applied_once_however_many_models_are_built() -> None:
    pytest.importorskip("langchain_aws")
    from langchain_aws import ChatBedrockConverse

    _bedrock_model("eu.anthropic.claude-sonnet-5-5", _FakeBedrockClient())
    patched = ChatBedrockConverse.bind_tools
    _bedrock_model("eu.anthropic.claude-opus-5-5", _FakeBedrockClient())

    assert ChatBedrockConverse.bind_tools is patched
    assert not hasattr(patched.__wrapped__, "__wrapped__"), "wrapped once, not once per model built"


def test_forced_tool_choice_unsupported_is_logged_when_the_model_is_built(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    pytest.importorskip("langchain_aws")

    with caplog.at_level(logging.INFO, logger="abt.llm_providers"):
        _bedrock_model("eu.anthropic.claude-sonnet-5-5", _FakeBedrockClient())
        _bedrock_model("eu.anthropic.claude-haiku-5-5", _FakeBedrockClient())

    messages = [r.getMessage() for r in caplog.records if "tool_choice" in r.getMessage()]
    assert len(messages) == 1
    assert "claude-sonnet-5-5" in messages[0] and "'auto'" in messages[0]


def test_a_model_langchain_aws_does_not_know_is_logged_with_the_way_out(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    pytest.importorskip("langchain_aws")

    with caplog.at_level(logging.INFO, logger="abt.llm_providers"):
        _bedrock_model("some.brand-new-model-v1:0", _FakeBedrockClient())

    (message,) = [r.getMessage() for r in caplog.records if "tool_choice" in r.getMessage()]
    assert "some.brand-new-model-v1:0" in message
    assert "supports_tool_choice_values" in message and "model_kwargs" in message
    assert "None" not in message and "none only" not in message


# --- the other providers keep the forced choice they always sent -----------------------


class _RecordingLlmServer:
    """A loopback server speaking the OpenAI and Anthropic wire formats: records each request body and
    answers with a call to the ``Answer`` tool, so a real SDK client can run LangChain's ToolStrategy loop."""

    def __init__(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        self.bodies: list[dict] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                server.bodies.append(body)
                if self.path.endswith("/messages"):
                    reply = {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": body["model"],
                        "content": [{"type": "tool_use", "id": "tu1", "name": "Answer", "input": {"summary": "Paris"}}],
                        "stop_reason": "tool_use",
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    }
                else:
                    call = {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "Answer", "arguments": '{"summary": "Paris"}'},
                    }
                    reply = {
                        "id": "c1",
                        "object": "chat.completion",
                        "created": 1,
                        "model": body["model"],
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    }
                payload = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                pass

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def llm_server():
    server = _RecordingLlmServer()
    yield server
    server.close()


def test_anthropic_provider_still_forces_the_schema_tool(llm_server: _RecordingLlmServer) -> None:
    """Anthropic's API took a forced choice for every model checked, and ``langchain-anthropic`` already
    drops it under extended thinking; abt must not second-guess that."""
    pytest.importorskip("langchain_anthropic")
    profile = _profile(
        model_id="anthropic:claude-sonnet-5-5",
        credentials={"anthropic": {"api_key": "sk-ant-test", "base_url": llm_server.url}},
    )

    result = _answer_through_tool_strategy(create_model(profile, model_id="anthropic:claude-sonnet-5-5"))

    assert result.summary == "Paris"
    assert [b["tool_choice"] for b in llm_server.bodies] == [{"type": "any"}]


def test_openai_provider_still_forces_the_schema_tool(llm_server: _RecordingLlmServer) -> None:
    """OpenAI-compatible endpoints get ``required``, as before; only ``bedrock_converse`` is adjusted."""
    pytest.importorskip("langchain_openai")
    profile = _profile(
        model_id="openai:gpt-4.1",
        credentials={"openai": {"api_key": "sk-test", "base_url": f"{llm_server.url}/v1"}},
    )

    result = _answer_through_tool_strategy(create_model(profile, model_id="openai:gpt-4.1"))

    assert result.summary == "Paris"
    assert [b["tool_choice"] for b in llm_server.bodies] == ["required"]


def test_supports_tool_choice_values_in_model_kwargs_overrides_what_langchain_aws_assumes() -> None:
    """The escape hatch for a model langchain-aws does not know (it declares no tool choice at all for those):
    say what the model takes in ``model_kwargs`` and abt sends it."""
    client = _FakeBedrockClient()
    model = _bedrock_model(
        "some.brand-new-model-v1:0", client, model_kwargs={"supports_tool_choice_values": ["auto", "any", "tool"]}
    )

    _answer_through_tool_strategy(model)

    assert client.tool_choices == [{"any": {}}]


def test_unknown_model_runs_without_a_forced_choice_by_default() -> None:
    client = _FakeBedrockClient()

    result = _answer_through_tool_strategy(_bedrock_model("some.brand-new-model-v1:0", client))

    assert result.summary == "Paris"
    assert client.tool_choices == [None]
