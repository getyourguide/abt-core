"""Integration coverage for ``abt chat``: real ``run_turn``/``ChatSession`` path against
``tests/fixtures/stress_project``'s ``chat`` agent (a standalone, tool-free, source-free agent
purpose-built for checkpoint smoke testing), with only the chat model mocked.

Proves two things that unit tests around ``run_turn`` cannot: that two turns in the same
process share thread context through the real sqlite checkpoint backend, and that
reopening a ``--thread-id`` in a *fresh* ``ChatSession`` restores history from sqlite
rather than from in-memory state.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

import abt.commands.chat.turn as turn_module
from abt.commands.chat.state import ChatSession
from abt.commands.chat.turn import _mock_sources_for_turn, render_node_lines, run_turn

pytestmark = pytest.mark.integration

# ``chat_smoke`` (tests/fixtures/stress_project/workflows/chat_smoke.yaml) is one node: the ``chat``
# agent, a standalone tool-free, source-free agent purpose-built for checkpoint smoke testing.
_CHAT_AGENT = "chat"
_CHAT_WORKFLOW = "chat_smoke"


class _ScriptedChatModel(BaseChatModel):
    """Minimal fake chat model that replays a canned response list, one per model call.

    Records the messages it was invoked with on ``calls`` so tests can inspect what the
    graph actually sent the model -- e.g. to prove that a resumed thread's checkpointed
    history was included, not just that the turn didn't crash.
    """

    responses: Sequence[BaseMessage] = []
    _i: int = 0
    calls: list[Any] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedChatModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls.append(messages)
        msg = self.responses[min(self._i, len(self.responses) - 1)]
        self._i += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "scripted"


@pytest.fixture(autouse=True)
def _type_smoke_project_context(type_smoke_root):
    """Bind tests/fixtures/stress_project as the active project: its ``abt.yaml`` declares
    ``run_lifecycle`` handlers (``SmokeAuditHandler``) that the runtime handler registry
    resolves from the active project's ``paths.handlers``. ``abt chat`` binds this during
    bootstrap; ``run_turn`` is called in-process here, so bind it (and unbind) explicitly."""
    from abt.project import context as project_context

    token = project_context._active_project_ctx.set(project_context.ProjectContext.from_root(type_smoke_root))
    yield
    project_context._active_project_ctx.reset(token)


@pytest.fixture
def type_smoke_profiles_dir(tmp_path) -> str:
    """``tests/fixtures/stress_project`` ships only ``profiles.yaml.example`` (real ``profiles.yaml``
    is gitignored, meant to hold real credentials). ``run_manifest_workflow`` requires *some*
    active profile even though our model calls are fully mocked (``get_model`` is patched), so
    write a throwaway ``profiles.yaml`` -- matching ``abt.yaml``'s ``profile: example`` /
    ``target: dev`` -- to a scratch dir and point ``ChatSession.profiles_dir`` at it, mirroring
    what ``profiles.yaml.example``'s own header says CI does (copy the example into place)."""
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "profiles.yaml").write_text(
        "example:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: bedrock_converse:eu.anthropic.claude-haiku-4-5-20251001-v1:0\n"
        "      region: eu-central-1\n"
        "      credentials: {}\n"
    )
    return str(profiles_dir)


def test_chat_agent_present(type_smoke_manifest) -> None:
    """Guard test: fail loudly (not with an obscure KeyError deep in run_turn) if
    tests/fixtures/stress_project's ``chat`` agent is ever renamed or removed."""
    assert _CHAT_AGENT in type_smoke_manifest.agents
    assert _CHAT_WORKFLOW in type_smoke_manifest.workflows


@pytest.mark.asyncio
async def test_second_turn_sees_first_prompt_via_shared_in_memory_session(
    type_smoke_root, type_smoke_manifest, type_smoke_profiles_dir
) -> None:
    """Renamed from ``test_second_turn_sees_first_via_shared_thread_id``: the original name
    claimed more than the body proved (only that the model was called twice, not that turn 2
    actually saw turn 1's content). This now asserts both facts explicitly; the sqlite-restore
    variant of this same proof -- a *fresh* ``ChatSession`` object, no in-memory link -- lives
    in ``test_reopening_thread_id_restores_history_from_sqlite`` below."""
    thread_id = f"chat-e2e-thread-{uuid.uuid4().hex[:8]}"
    session = ChatSession(
        workflow=_CHAT_WORKFLOW,
        manifest=type_smoke_manifest,
        thread_id=thread_id,
        project_root=type_smoke_root,
        profiles_dir=type_smoke_profiles_dir,
    )
    model = _ScriptedChatModel(responses=[AIMessage(content="first turn done"), AIMessage(content="second turn done")])
    with patch("abt.runtime.agent_factory.get_model", return_value=model):
        first = await run_turn(session, "hello, remember the number 7")
        second = await run_turn(session, "what number did I ask you to remember?")

    assert first.ok
    assert second.ok
    # Both turns dispatched through the same in-process session/thread_id; the model was
    # called twice (once per turn), proving the second turn actually ran the workflow again
    # rather than short-circuiting.
    assert model._i == 2
    # And turn 2 actually saw turn 1's content in the messages sent to the model, not just
    # that a second model call happened.
    sent_texts = [str(getattr(m, "content", m)) for call_messages in model.calls for m in call_messages]
    assert any("7" in text for text in sent_texts), (
        f"expected turn 1's prompt ('...remember the number 7') in messages sent for turn 2, got: {sent_texts}"
    )


@pytest.mark.asyncio
async def test_reopening_thread_id_restores_history_from_sqlite(
    type_smoke_root, type_smoke_manifest, type_smoke_profiles_dir
) -> None:
    # Unique per test run (not a fixed literal): the real tests/fixtures/stress_project sqlite
    # checkpoint db persists across test runs, so a fixed thread_id could let this
    # assertion pass on a *previous* run's leftover "42" in history even if persistence
    # genuinely regressed in this run.
    thread_id = f"chat-e2e-resume-{uuid.uuid4().hex[:8]}"

    session1 = ChatSession(
        workflow=_CHAT_WORKFLOW,
        manifest=type_smoke_manifest,
        thread_id=thread_id,
        project_root=type_smoke_root,
        profiles_dir=type_smoke_profiles_dir,
    )
    model1 = _ScriptedChatModel(responses=[AIMessage(content="turn one")])
    with patch("abt.runtime.agent_factory.get_model", return_value=model1):
        first = await run_turn(session1, "hello, remember the number 42")

    assert first.ok

    # Fresh ChatSession object (not the same session1 reused) with the same thread_id and
    # project_root -- the only thing carrying continuity across it is the sqlite checkpoint
    # backend on disk. If session2 could not see session1's history, this would only prove
    # something about in-memory state, not persistence.
    session2 = ChatSession(
        workflow=_CHAT_WORKFLOW,
        manifest=type_smoke_manifest,
        thread_id=thread_id,
        project_root=type_smoke_root,
        profiles_dir=type_smoke_profiles_dir,
    )
    model2 = _ScriptedChatModel(responses=[AIMessage(content="turn two, remembers turn one")])
    with patch("abt.runtime.agent_factory.get_model", return_value=model2):
        second = await run_turn(session2, "what number did I ask you to remember?")

    assert second.ok
    # The real proof of sqlite persistence: session2 is a brand-new ChatSession/model with
    # no in-memory link to session1, yet the messages the graph sent to model2 must contain
    # session1's turn -- restored purely from the on-disk checkpoint keyed by thread_id.
    assert model2.calls, "model2 was never invoked"
    sent_texts = [str(getattr(m, "content", m)) for call_messages in model2.calls for m in call_messages]
    assert any("42" in text for text in sent_texts), (
        f"expected session1's prompt ('...remember the number 42') in history sent to "
        f"the resumed thread, got: {sent_texts}"
    )


# --------------------------------------------------------------------------------------
# Real WORKFLOW-shaped dispatch (not agent-shaped)
#
# Everything above dispatches ``tests/fixtures/stress_project``'s bare ``chat`` AGENT, which takes
# the coordinator's agent branch. Every real ``abt chat`` invocation instead dispatches a
# genuine ``workflows/*.yaml`` workflow through ``run_workflow_dispatch`` -- a completely
# different code path. That gap is exactly why the "sources are never actually mocked" bug
# (run_turn passing an empty ``mock_sources``, so compose fetched every source LIVE) was
# invisible to every existing test. These tests close it with the real, unpatched
# ``compile_manifest`` + ``run_turn`` over ``tests/fixtures/workflow_project``'s ``chat_multi_source`` fixture
# (triage declares [ticket], detect declares [alert]), mocking only the chat model.
# --------------------------------------------------------------------------------------

_MULTI_SOURCE_WORKFLOW = "chat_multi_source"


class _ScriptedStructuredChatModel(_ScriptedChatModel):
    """``_ScriptedChatModel`` that can satisfy an ``output_schema:``.

    ``tests/fixtures/workflow_project``'s ``triage``/``detect`` both declare ``output_schema:``, which the agent
    factory implements with LangChain's ``ToolStrategy`` -- the model is expected to answer
    with a *tool call* named after the schema, not free text. So: remember what ``bind_tools``
    was handed, and reply with a tool call for the first bound tool, filling its args from
    ``structured_args``. Plain-text replies (no tools bound) fall through to the base class.
    """

    structured_args: dict = {}
    bound_tool_names: list = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedStructuredChatModel:
        names = []
        for tool in tools or []:
            name = getattr(tool, "name", None) or getattr(tool, "__name__", None)
            if name is None and isinstance(tool, dict):
                name = tool.get("name") or (tool.get("function") or {}).get("name")
            if name is None and isinstance(tool, type):
                name = tool.__name__
            if name:
                names.append(str(name))
        self.bound_tool_names = names
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls.append(messages)
        if not self.bound_tool_names:
            msg: BaseMessage = self.responses[min(self._i, len(self.responses) - 1)]
        else:
            tool_name = self.bound_tool_names[0]
            msg = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": tool_name,
                        "args": dict(self.structured_args.get(tool_name, {})),
                        "id": f"call-{self._i}",
                        "type": "tool_call",
                    }
                ],
            )
        self._i += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])


@pytest.fixture
def workflow_root(abt_repo_root) -> Path:
    return abt_repo_root / "tests" / "fixtures" / "workflow_project"


@pytest.fixture
def workflow_profiles_dir(tmp_path) -> str:
    """A throwaway ``profiles.yaml`` matching ``tests/fixtures/workflow_project/abt.yaml``'s ``profile: example``.

    Deliberately NOT the real (gitignored, live-credentialed) ``tests/fixtures/workflow_project/profiles.yaml``:
    this test must be hermetic, and a test that could reach real providers is precisely the
    class of bug it exists to guard against.
    """
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "profiles.yaml").write_text(
        "example:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: bedrock_converse:eu.anthropic.claude-haiku-4-5-20251001-v1:0\n"
        "      region: eu-central-1\n"
        "      credentials:\n"
        "        static_text:\n"
        '          token: "not-needed"\n'
    )
    return str(profiles_dir)


@pytest.fixture
def workflow_manifest(workflow_root):
    """Real, unpatched compile of ``tests/fixtures/workflow_project`` -- the same call ``abt chat`` makes at
    startup (``compile_selector=None`` for a declared workflow, ``use_partial_parse=True``)."""
    import os

    from abt.artifacts import compile_manifest as _compile_manifest

    prev = os.environ.get("ABT_MOCK_EXTERNAL_CONTEXT")
    os.environ["ABT_MOCK_EXTERNAL_CONTEXT"] = "1"
    try:
        return _compile_manifest(workflow_root, compile_selector=None, use_partial_parse=True)
    finally:
        if prev is None:
            os.environ.pop("ABT_MOCK_EXTERNAL_CONTEXT", None)
        else:
            os.environ["ABT_MOCK_EXTERNAL_CONTEXT"] = prev


def _multi_source_session(root: Path, profiles_dir: str, **kwargs) -> ChatSession:
    return ChatSession(
        workflow=_MULTI_SOURCE_WORKFLOW,
        thread_id=f"chat-e2e-workflow-{uuid.uuid4().hex[:8]}",
        project_root=root,
        profiles_dir=profiles_dir,
        checkpoint_backend="memory",
        **kwargs,
    )


def test_multi_source_workflow_is_present_in_the_workflow_manifest(workflow_manifest) -> None:
    """Guard test: fail loudly here, not with an obscure KeyError inside run_turn, if the
    ``chat_multi_source`` fixture workflow is ever renamed or removed."""
    assert _MULTI_SOURCE_WORKFLOW in workflow_manifest.workflows
    assert {"triage", "detect"} <= set(workflow_manifest.agents)


@pytest.mark.asyncio
async def test_workflow_dispatch_runs_every_node_and_uses_the_mock_table(
    workflow_root, workflow_manifest, workflow_profiles_dir
) -> None:
    """The workflow-shaped end-to-end proof, through real ``compile_manifest`` + ``run_turn``
    with only the model mocked:

    (a) the two-node workflow compiles and runs successfully,
    (b) BOTH nodes show up in ``render_node_lines``'s per-turn echo, and
    (c) what each node actually received traces back to the session's mock table -- the mock
        payloads appear verbatim in the messages the graph sent the model, so nothing was
        fetched live behind the mock table's back.
    """
    session = _multi_source_session(
        workflow_root,
        workflow_profiles_dir,
        manifest=workflow_manifest,
        mocks={"ticket": "MOCKED-TICKET-PAYLOAD-7f3a", "alert": "MOCKED-ALERT-PAYLOAD-91cd"},
    )
    model = _ScriptedStructuredChatModel(
        responses=[AIMessage(content="ok")],
        structured_args={
            "TriageRoute": {"route": "escalate", "summary": "checkout is down"},
            "DetectResult": {"severity": "high", "summary": "checkout latency spike"},
        },
    )

    with patch("abt.runtime.agent_factory.get_model", return_value=model):
        result = await run_turn(session, "why was this escalated?")

    assert result.ok, f"workflow dispatch failed: {result!r}"

    # (b) both workflow nodes appear in the per-turn echo.
    lines = render_node_lines(result)
    rendered = "\n".join(lines)
    assert "triage" in rendered, f"triage missing from node echo: {lines}"
    assert "detect" in rendered, f"detect missing from node echo: {lines}"

    # (c) the payloads the nodes saw came from the mock table, verbatim.
    sent_texts = [str(getattr(m, "content", m)) for call_messages in model.calls for m in call_messages]
    blob = "\n".join(sent_texts)
    assert "MOCKED-TICKET-PAYLOAD-7f3a" in blob, f"triage did not receive its mock payload: {sent_texts}"
    assert "MOCKED-ALERT-PAYLOAD-91cd" in blob, f"detect did not receive its mock payload: {sent_texts}"


@pytest.mark.asyncio
async def test_workflow_dispatch_mocks_every_source_by_default(
    workflow_root, workflow_manifest, workflow_profiles_dir
) -> None:
    """CRITICAL guard, on the real workflow-dispatch path: a session with an untouched mock
    table (no ``/source mock``, no ``/source live``) must still send an entry for EVERY source
    to the dispatch. ``abt.core.compose.fetch_agent_source_payloads`` fetches a source for
    REAL whenever its name is absent from ``mock_sources``, so an empty dict meant every
    source fetched live on the very first turn while ``/source list`` claimed "mocked"."""
    session = _multi_source_session(workflow_root, workflow_profiles_dir, manifest=workflow_manifest)

    assert session.mocks == {}
    assert session.live == set()
    assert _mock_sources_for_turn(session) == {"ticket": "", "alert": ""}

    captured: dict = {}
    real_run_manifest_workflow = turn_module.run_manifest_workflow

    async def _spy(*args, **kwargs):
        captured.update(kwargs)
        return await real_run_manifest_workflow(*args, **kwargs)

    model = _ScriptedStructuredChatModel(
        responses=[AIMessage(content="ok")],
        structured_args={
            "TriageRoute": {"route": "escalate", "summary": "checkout is down"},
            "DetectResult": {"severity": "low", "summary": "nothing provided"},
        },
    )
    with (
        patch("abt.runtime.agent_factory.get_model", return_value=model),
        patch.object(turn_module, "run_manifest_workflow", _spy),
    ):
        result = await run_turn(session, "what do you know?")

    assert result.ok, f"workflow dispatch failed: {result!r}"
    assert captured["mock_sources"] == {"ticket": "", "alert": ""}
    assert captured["skip_exposures"] is True
