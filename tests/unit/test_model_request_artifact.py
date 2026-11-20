from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from abt.infra.io.workspace import agent_run_dir_var

SENTINEL = "SENTINEL-PROMPT-7f3a"


class _FakeToolChat(FakeListChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        from langchain_core.utils.function_calling import convert_to_openai_tool

        return self.bind(tools=[convert_to_openai_tool(t) for t in tools], **kwargs)


class _UserMiddleware(AgentMiddleware):
    name = "SentinelUserMiddleware"


@tool
def lookup_ticket(ticket_id: str) -> str:
    """Look up a ticket by its id."""
    return ticket_id


def test_first_model_request_is_written_to_the_run_dir(tmp_path: Path) -> None:
    from abt.runtime.agent_factory import create_agent_from_config
    from abt.runtime.config import AgentConfig

    cfg = AgentConfig(name="artifact-agent", system_prompt=f"You are a test agent. {SENTINEL}", tools=[lookup_ticket])
    model = _FakeToolChat(responses=["done"])

    run_dir_token = agent_run_dir_var.set(tmp_path)
    try:
        with (
            patch("abt.runtime.agent_factory.get_model", return_value=model),
            patch(
                "abt.runtime.middleware_builder.build_middleware_stack",
                return_value=[_UserMiddleware()],
            ),
        ):
            agent = create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=None)
            agent.invoke({"messages": [HumanMessage(content="hi")]})
    finally:
        agent_run_dir_var.reset(run_dir_token)

    path = tmp_path / "model_request.json"
    assert path.is_file()
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert SENTINEL in payload["system_prompt"]
    assert "lookup_ticket" in [t["name"] for t in payload["tools"]]
    origins = {(m["name"], m["origin"]) for m in payload["middleware"]}
    assert ("SentinelUserMiddleware", "user") in origins
    assert "framework" in {m["origin"] for m in payload["middleware"]}
    assert payload["sizes"]["system_prompt"]["chars"] == len(payload["system_prompt"])
    assert payload["sizes"]["tools"]["chars"] > 0


@tool
def login(token: str) -> str:
    """Log in with a token."""
    return token


def _run(tmp_path: Path, cfg: Any, *, use_async: bool = False, run_dir: Path | None = None) -> None:
    import asyncio

    from abt.runtime.agent_factory import create_agent_from_config

    model = _FakeToolChat(responses=["done"])
    reset = agent_run_dir_var.set(run_dir)
    try:
        with (
            patch("abt.runtime.agent_factory.get_model", return_value=model),
            patch("abt.runtime.middleware_builder.build_middleware_stack", return_value=[]),
        ):
            agent = create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=None)
            msgs = {"messages": [HumanMessage(content="hi")]}
            if use_async:
                asyncio.run(agent.ainvoke(msgs))
            else:
                agent.invoke(msgs)
    finally:
        agent_run_dir_var.reset(reset)


def test_async_path_records_and_tool_schema_keeps_sensitive_looking_args(tmp_path: Path) -> None:
    from abt.runtime.config import AgentConfig

    cfg = AgentConfig(name="a", system_prompt="p", tools=[login])
    _run(tmp_path, cfg, use_async=True, run_dir=tmp_path)

    payload = json.loads((tmp_path / "model_request.json").read_text(encoding="utf-8"))
    schema = next(t for t in payload["tools"] if t["name"] == "login")["args_schema"]
    assert schema["properties"]["token"] != "***"
    assert payload["sizes"]["system_prompt"]["chars"] == len(payload["system_prompt"])


def test_a_call_without_a_run_dir_does_not_disable_later_recording(tmp_path: Path) -> None:
    from langchain_core.messages import SystemMessage

    from abt.infra.llm.model_request_recorder import ModelRequestRecorder

    recorder = ModelRequestRecorder(agent_name="a", middleware=[])
    messages = [[SystemMessage(content="p")]]
    recorder.on_chat_model_start({}, messages, invocation_params={})
    assert list(tmp_path.iterdir()) == []

    token = agent_run_dir_var.set(tmp_path)
    try:
        recorder.on_chat_model_start({}, messages, invocation_params={})
    finally:
        agent_run_dir_var.reset(token)
    assert (tmp_path / "model_request.json").is_file()


def test_credentials_in_tool_schema_values_are_masked_but_names_are_kept(tmp_path: Path) -> None:
    secret = "-".join(["xoxb", "1" * 12, "a" * 16])
    tool = {"name": "login", "description": "d", "input_schema": {"properties": {"token": {"description": secret}}}}
    payload = _record(tmp_path, [], [tool])

    assert payload is not None
    prop = payload["tools"][0]["args_schema"]["properties"]["token"]
    assert secret not in prop["description"]


def test_sizes_use_the_tokenizer(tmp_path: Path) -> None:
    from langchain_core.messages import SystemMessage

    from abt.infra.token_estimator import estimate_tokens

    text = '{"a": 1, "b": [1, 2, 3]}' * 40
    payload = _record(tmp_path, [SystemMessage(content=text)], [])

    assert payload is not None
    assert payload["sizes"]["system_prompt"] == {"chars": len(text), "approx_tokens": estimate_tokens(text)}


def _finish(tmp_path: Path, message: Any) -> dict[str, Any]:
    from langchain_core.outputs import ChatGeneration, LLMResult

    from abt.infra.llm.model_request_recorder import ModelRequestRecorder

    recorder = ModelRequestRecorder(agent_name="a", middleware=[])
    token = agent_run_dir_var.set(tmp_path)
    try:
        recorder.on_chat_model_start({}, [[HumanMessage(content="hi")]], invocation_params={}, run_id="r1")
    finally:
        agent_run_dir_var.reset(token)
    recorder.on_llm_end(LLMResult(generations=[[ChatGeneration(message=message)]]), run_id="r1")
    return json.loads((tmp_path / "model_request.json").read_text(encoding="utf-8"))


def test_provider_reported_usage_is_added_after_the_call(tmp_path: Path) -> None:
    from langchain_core.messages import AIMessage

    message = AIMessage(content="ok", usage_metadata={"input_tokens": 4006, "output_tokens": 12, "total_tokens": 4018})
    payload = _finish(tmp_path, message)

    assert payload["usage"] == {"input_tokens": 4006, "output_tokens": 12}
    assert [p.name for p in tmp_path.iterdir()] == ["model_request.json"]


def test_usage_is_omitted_when_the_provider_reports_none(tmp_path: Path) -> None:
    from langchain_core.messages import AIMessage

    assert "usage" not in _finish(tmp_path, AIMessage(content="ok"))


def test_first_request_wins(tmp_path: Path) -> None:
    from abt.runtime.config import AgentConfig

    (tmp_path / "model_request.json").write_text("first", encoding="utf-8")
    _run(tmp_path, AgentConfig(name="a", system_prompt="p"), run_dir=tmp_path)
    assert (tmp_path / "model_request.json").read_text(encoding="utf-8") == "first"
    assert [p.name for p in tmp_path.iterdir()] == ["model_request.json"]


def _record(tmp_path: Path, messages: list[Any], tools: list[Any]) -> dict[str, Any] | None:
    from abt.infra.llm.model_request_recorder import ModelRequestRecorder

    token = agent_run_dir_var.set(tmp_path)
    try:
        ModelRequestRecorder(agent_name="a", middleware=[]).on_chat_model_start(
            {}, [messages], invocation_params={"tools": tools}
        )
    finally:
        agent_run_dir_var.reset(token)
    path = tmp_path / "model_request.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def test_provider_wire_formats_and_server_tools_are_listed(tmp_path: Path) -> None:
    from langchain_core.messages import SystemMessage

    tools = [
        {
            "type": "function",
            "function": {"name": "openai_style", "description": "d", "parameters": {"type": "object"}},
        },
        {"name": "anthropic_style", "description": "d", "input_schema": {"type": "object"}},
        {"type": "web_search_20250305", "name": "web_search"},
    ]
    payload = _record(tmp_path, [SystemMessage(content=[{"type": "text", "text": "blocks"}])], tools)

    assert payload is not None
    assert payload["system_prompt"] == "blocks"
    assert [t["name"] for t in payload["tools"]] == ["openai_style", "anthropic_style", "web_search"]
    assert payload["tools"][0]["args_schema"] == {"type": "object"}
    assert payload["tools"][1]["args_schema"] == {"type": "object"}


def test_credentials_in_the_prompt_are_masked(tmp_path: Path) -> None:
    from langchain_core.messages import SystemMessage

    # Assembled at runtime so no token-shaped literal sits in the source for secret scanners.
    secret = "-".join(["xoxb", "1" * 12, "a" * 16])
    payload = _record(tmp_path, [SystemMessage(content=f"token is {secret}")], [])

    assert payload is not None
    assert secret not in payload["system_prompt"]


def test_a_failed_write_never_breaks_the_call_or_leaves_files(tmp_path: Path) -> None:
    from langchain_core.messages import SystemMessage

    with patch("abt.infra.llm.model_request_recorder.os.link", side_effect=OSError("disk full")):
        assert _record(tmp_path, [SystemMessage(content="p")], []) is None
    assert list(tmp_path.iterdir()) == []
