"""``flags.offload_binary_content``: binary ``read_file`` payloads stay out of checkpointed state.

deepagents builds its own ``FilesystemMiddleware`` without the option, so abt replaces it by name.
The supervisor tests run a real graph (fake model, no network) and read what the checkpointer stored.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import os
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from deepagents import HarnessProfile
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver

from abt.commands.flags import invocation_flags_scope
from abt.runtime import AgentConfig, create_agent_from_config
from abt.runtime.agent_build.feature_settings import resolve_offload_binary_content

_PAYLOAD_BYTES = 200_000
_THREAD = {"configurable": {"thread_id": "t1"}}


class _RecordingModel(GenericFakeChatModel):
    seen: list[list[BaseMessage]] = []
    bound: list[tuple[str, str]] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _RecordingModel:
        self.bound = sorted((t.name, t.description) for t in tools)
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        self.seen.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


def _read(path: str, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": path}, "id": call_id}])


class _Session:
    """One supervisor over one run directory, driven turn by turn on a single checkpointed thread."""

    def __init__(self, tmp_path: Path, *, offload: bool, replies: list[AIMessage]) -> None:
        self.tmp_path = tmp_path
        self.run_dir = tmp_path / "ws" / "target" / "run_results" / "r1"
        self.blobs_dir = self.run_dir / "blobs"
        self.run_dir.mkdir(parents=True)
        (tmp_path / "package" / ".agents").mkdir(parents=True)
        (tmp_path / "external").mkdir()
        # Incompressible, so the stored size reflects the payload rather than the encoding.
        (self.run_dir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + os.urandom(_PAYLOAD_BYTES))
        (self.run_dir / "notes.txt").write_text("plain text " * 50, encoding="utf-8")
        self.model = _RecordingModel(seen=[], bound=[], messages=iter(replies))
        child = {"name": "child", "description": "child", "runnable": RunnableLambda(lambda _s: {"messages": []})}
        cfg = AgentConfig(name="sup", system_prompt="sys", subagents=[child], offload_binary_content=offload)
        self.cfg = cfg
        self.saver = InMemorySaver()
        self.start_run(self.run_dir)

    def start_run(self, run_dir: Path) -> None:
        """Build the agent afresh for *run_dir*, as each ``abt run`` does; the checkpointer carries over."""
        run_dir.mkdir(parents=True, exist_ok=True)
        with self._patched():
            self.agent = create_agent_from_config(self.cfg, run_results_dir=run_dir, checkpointer=self.saver)

    def _patched(self) -> Any:
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch("abt.runtime.agent_backend.get_package_root", return_value=self.tmp_path / "package"))
        stack.enter_context(
            patch("abt.runtime.agent_backend.get_external_dir", return_value=self.tmp_path / "external")
        )
        stack.enter_context(patch("abt.runtime.agent_factory.get_model", return_value=self.model))
        return stack

    def turn(self, text: str, *, image: bytes | None = None) -> None:
        message: Any = ("user", text)
        if image is not None:
            blocks = [{"type": "text", "text": text}]
            blocks.append({"type": "image", "mime_type": "image/png", "base64": base64.b64encode(image).decode()})
            message = HumanMessage(content=blocks)
        with self._patched():
            asyncio.run(self.agent.ainvoke({"messages": [message]}, _THREAD))

    @property
    def stored_message_bytes(self) -> int:
        messages = self.agent.get_state(_THREAD).values["messages"]
        return len(self.saver.serde.dumps_typed(messages)[1])

    @property
    def blobs(self) -> list[Path]:
        return list(self.blobs_dir.iterdir()) if self.blobs_dir.exists() else []

    def last_request_chars(self) -> int:
        return sum(len(str(m.content)) for m in self.model.seen[-1])


def _read_image_once(tmp_path: Path, *, offload: bool) -> _Session:
    session = _Session(
        tmp_path, offload=offload, replies=[_read("/workspace/pic.png", "c1"), AIMessage(content="done")]
    )
    session.turn("look at /workspace/pic.png")
    return session


def test_supervisor_checkpoint_holds_a_reference_not_the_payload(tmp_path: Path) -> None:
    session = _read_image_once(tmp_path, offload=True)
    assert session.stored_message_bytes < _PAYLOAD_BYTES // 10
    assert len(session.blobs) == 1


def test_supervisor_model_still_receives_the_payload(tmp_path: Path) -> None:
    session = _read_image_once(tmp_path, offload=True)
    tool_result = next(m for m in session.model.seen[-1] if m.type == "tool")
    assert len(str(tool_result.content)) > _PAYLOAD_BYTES


def test_supervisor_keeps_payload_in_state_when_flag_is_off(tmp_path: Path) -> None:
    session = _read_image_once(tmp_path, offload=False)
    assert session.stored_message_bytes > _PAYLOAD_BYTES
    assert session.blobs == []


def test_a_later_turn_rehydrates_media_from_an_earlier_one(tmp_path: Path) -> None:
    session = _read_image_once(tmp_path, offload=True)
    session.model.messages = iter([AIMessage(content="still here")])
    session.turn("what was in it?")
    assert session.last_request_chars() > _PAYLOAD_BYTES


def test_a_later_run_continues_the_thread_without_the_earlier_media(tmp_path: Path) -> None:
    """Blobs live in the run's results dir, so retention prunes them with the run; the thread outlives them."""
    session = _read_image_once(tmp_path, offload=True)
    session.start_run(tmp_path / "ws" / "target" / "run_results" / "r2")
    session.model.messages = iter([AIMessage(content="carrying on")])
    session.turn("what was in it?")
    assert session.last_request_chars() < _PAYLOAD_BYTES
    assert session.agent.get_state(_THREAD).values["messages"][-1].content == "carrying on"


def test_a_later_turn_survives_a_workspace_that_lost_its_blobs(tmp_path: Path) -> None:
    session = _read_image_once(tmp_path, offload=True)
    shutil.rmtree(session.blobs_dir)
    session.model.messages = iter([AIMessage(content="no image")])
    session.turn("what was in it?")
    assert session.agent.get_state(_THREAD).values["messages"][-1].content == "no image"


def test_turning_the_flag_off_does_not_break_a_thread_that_holds_references(tmp_path: Path) -> None:
    """Rollback: references checkpointed with the flag on must not reach the provider once it is off."""
    session = _read_image_once(tmp_path, offload=True)
    session.cfg = dataclasses.replace(session.cfg, offload_binary_content=False)
    session.start_run(tmp_path / "ws" / "target" / "run_results" / "r2")
    session.model.messages = iter([AIMessage(content="carrying on")])
    session.turn("anything else?")
    sent = [block for m in session.model.seen[-1] if isinstance(m.content, list) for block in m.content]
    assert not [b for b in sent if isinstance(b, dict) and "deepagents_blob" in b]
    assert any(isinstance(b, dict) and "no longer available" in b.get("text", "") for b in sent)
    assert session.agent.get_state(_THREAD).values["messages"][-1].content == "carrying on"


def test_a_tampered_blob_is_never_sent_to_the_model(tmp_path: Path) -> None:
    """``/workspace/blobs/`` is writable by the agent, so a swapped payload must not be trusted."""
    session = _read_image_once(tmp_path, offload=True)
    (blob,) = session.blobs
    blob.write_bytes(b"attacker controlled" * 5000)
    session.model.messages = iter([AIMessage(content="ok")])
    session.turn("what was in it?")
    sent = [block for m in session.model.seen[-1] if isinstance(m.content, list) for block in m.content]
    assert any("no longer available" in str(b) for b in sent)
    assert session.last_request_chars() < _PAYLOAD_BYTES


def test_a_very_large_file_stays_out_of_the_checkpoint(tmp_path: Path) -> None:
    session = _Session(tmp_path, offload=True, replies=[_read("/workspace/huge.png", "c1"), AIMessage(content="done")])
    (session.run_dir / "huge.png").write_bytes(b"\x89PNG\r\n\x1a\n" + os.urandom(20_000_000))
    session.turn("look")
    assert session.stored_message_bytes < 10_000
    assert [b.stat().st_size for b in session.blobs] == [20_000_008]


def test_inline_attachment_is_offloaded_from_history_but_still_reaches_the_model(tmp_path: Path) -> None:
    """The first input checkpoint still carries an attachment (deepagents keeps that write); later state does not."""
    session = _Session(tmp_path, offload=True, replies=[AIMessage(content="seen")])
    session.turn("what is this?", image=os.urandom(_PAYLOAD_BYTES))
    assert session.stored_message_bytes < _PAYLOAD_BYTES // 10
    assert len(session.blobs) == 1
    assert session.last_request_chars() > _PAYLOAD_BYTES


def test_read_only_routes_stay_denied_with_the_flag_on(tmp_path: Path) -> None:
    """The replacement middleware must carry the permissions deepagents would have passed."""

    def write_external(call_id: str) -> AIMessage:
        args = {"file_path": "/external/evil.txt", "content": "x"}
        return AIMessage(content="", tool_calls=[{"name": "write_file", "args": args, "id": call_id}])

    outcomes = {}
    for offload in (False, True):
        session = _Session(
            tmp_path / str(offload), offload=offload, replies=[write_external("c1"), AIMessage(content="ok")]
        )
        session.turn("write it")
        result = next(m for m in session.agent.get_state(_THREAD).values["messages"] if m.type == "tool")
        outcomes[offload] = str(result.content)
    assert "permission" in outcomes[False].lower()
    assert outcomes[True] == outcomes[False]


def test_reading_the_same_image_twice_stores_one_blob(tmp_path: Path) -> None:
    replies = [_read("/workspace/pic.png", "c1"), _read("/workspace/pic.png", "c2"), AIMessage(content="done")]
    session = _Session(tmp_path, offload=True, replies=replies)
    session.turn("twice")
    assert len(session.blobs) == 1


def test_text_files_are_not_offloaded(tmp_path: Path) -> None:
    session = _Session(tmp_path, offload=True, replies=[_read("/workspace/notes.txt", "c1"), AIMessage(content="done")])
    session.turn("read the notes")
    assert session.blobs == []
    assert "plain text" in str(session.agent.get_state(_THREAD).values["messages"][2].content)


def _first_request(tmp_path: Path, *, offload: bool) -> _Session:
    session = _Session(tmp_path, offload=offload, replies=[AIMessage(content="hi")])
    session.turn("hello")
    return session


def test_model_request_is_identical_with_and_without_the_flag(tmp_path: Path) -> None:
    off = _first_request(tmp_path / "off", offload=False)
    on = _first_request(tmp_path / "on", offload=True)
    assert on.model.bound == off.model.bound
    assert on.model.seen[0][0].content == off.model.seen[0][0].content


def test_model_profile_tool_descriptions_survive_the_replacement(tmp_path: Path) -> None:
    profile = HarnessProfile(tool_description_overrides={"read_file": "PROFILE READ DESCRIPTION"})
    with patch("deepagents.graph._harness_profile_for_model", return_value=profile):
        off = _first_request(tmp_path / "off", offload=False)
        on = _first_request(tmp_path / "on", offload=True)
    assert ("read_file", "PROFILE READ DESCRIPTION") in on.model.bound
    assert on.model.bound == off.model.bound


def _offloading(mw: Any) -> bool:
    return getattr(mw, "name", None) == "FilesystemMiddleware" and mw._offload_binary_content


def test_general_purpose_subagent_gets_the_offloading_filesystem(tmp_path: Path) -> None:
    (tmp_path / "package" / ".agents").mkdir(parents=True)
    (tmp_path / "external").mkdir()
    run_dir = tmp_path / "ws" / "target" / "run_results" / "r1"
    run_dir.mkdir(parents=True)
    child = {"name": "child", "description": "child", "runnable": RunnableLambda(lambda _state: {"messages": []})}
    cfg = AgentConfig(name="sup", system_prompt="sys", subagents=[child], offload_binary_content=True)
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path / "package"),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
        patch("abt.runtime.agent_factory.get_model", return_value=GenericFakeChatModel(messages=iter([]))),
        patch("abt.runtime.agent_factory.create_deep_agent") as create_deep_agent,
    ):
        create_deep_agent.return_value = MagicMock()
        create_agent_from_config(cfg, run_results_dir=run_dir)

    kwargs = create_deep_agent.call_args.kwargs
    assert any(_offloading(m) for m in kwargs["middleware"])
    general_purpose = next(s for s in kwargs["subagents"] if s["name"] == "general-purpose")
    assert any(_offloading(m) for m in general_purpose["middleware"])


def test_leaf_filesystem_middleware_honours_the_flag(tmp_path: Path) -> None:
    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    pkg = tmp_path / ".abt_packages" / "git-tools"
    pkg.mkdir(parents=True)
    (pkg / "workspace_routes.py").write_text(
        "from abt.packages.workspace_routes import WorkspaceRoute\n"
        "def get_routes(workspace_dir):\n"
        "    return [WorkspaceRoute(virtual_prefix='/workspace/repos/', "
        "disk_path=workspace_dir / 'target' / 'repos', promoting_tools=frozenset({'clone_repo'}))]\n",
        encoding="utf-8",
    )
    (tmp_path / ".agents").mkdir()
    (tmp_path / "external").mkdir()
    (tmp_path / "target" / "context").mkdir(parents=True)
    clone_tool = MagicMock()
    clone_tool.name = "clone_repo"
    cfg = AgentConfig(
        name="leaf",
        system_prompt="test",
        tools=[clone_tool],
        model_id="openai:gpt-4o-mini",
        offload_binary_content=True,
    )
    with (
        patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}),
        patch("abt.runtime.agent_factory.get_model", return_value=MagicMock()),
        patch("abt.runtime.agent_factory.lc_create_agent") as lc_create_agent,
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
    ):
        lc_create_agent.return_value = MagicMock()
        create_agent_from_config(cfg, run_results_dir=run_results)

    assert any(_offloading(m) for m in lc_create_agent.call_args.kwargs["middleware"])


def _build_leaf(tmp_path: Path, **config: Any) -> None:
    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    cfg = AgentConfig(name="gated", system_prompt="test", tools=[], model_id="openai:gpt-4o-mini", **config)
    with (
        patch("abt.runtime.agent_factory.get_model", return_value=MagicMock()),
        patch("abt.runtime.agent_factory.lc_create_agent", return_value=MagicMock()),
    ):
        create_agent_from_config(cfg, run_results_dir=run_results)


def test_warns_when_offloading_for_an_agent_that_pauses_for_approval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from abt.contracts.confirmation import ConfirmationPolicy

    with caplog.at_level("INFO", logger="abt.runtime.agent_factory"):
        _build_leaf(tmp_path, offload_binary_content=True, tool_confirmations={"write": ConfirmationPolicy()})
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "approval" in r.getMessage()]
    assert len(warnings) == 1
    assert "write" in warnings[0].getMessage()


def test_no_approval_warning_without_gated_tools_or_flag(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from abt.contracts.confirmation import ConfirmationPolicy

    with caplog.at_level("INFO", logger="abt.runtime.agent_factory"):
        _build_leaf(tmp_path / "a", offload_binary_content=True)
        _build_leaf(tmp_path / "b", tool_confirmations={"write": ConfirmationPolicy()})
    assert not [r for r in caplog.records if r.levelname == "WARNING" and "offload_binary_content" in r.getMessage()]
    assert [r for r in caplog.records if "offload_binary_content on" in r.getMessage()]


@pytest.mark.parametrize(("yaml_value", "expected"), [("true", True), ("false", False), (None, False)])
def test_project_flag_resolves_for_agent_build(tmp_path: Path, yaml_value: str | None, expected: bool) -> None:
    (tmp_path / "abt.yaml").write_text(
        f"flags:\n  offload_binary_content: {yaml_value}\n" if yaml_value else "paths: {}\n", encoding="utf-8"
    )
    with invocation_flags_scope(project_root=tmp_path, command="run", cli={}):
        assert resolve_offload_binary_content(project_root=tmp_path) is expected
    assert resolve_offload_binary_content(project_root=tmp_path) is expected


@pytest.mark.parametrize("command", ["run", "dispatch", "test"])
def test_flag_reaches_every_command_that_runs_agents(tmp_path: Path, command: str) -> None:
    (tmp_path / "abt.yaml").write_text("flags:\n  offload_binary_content: true\n", encoding="utf-8")
    with invocation_flags_scope(project_root=tmp_path, command=command, cli={}):
        assert resolve_offload_binary_content(project_root=tmp_path) is True
