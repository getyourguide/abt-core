"""Unit tests for :mod:`abt.commands.modify`."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from abt.commands.modify import modify_from_prompt
from abt.commands.scaffold.edits import FileEdit
from abt.commands.scaffold.plan import GeneratedFile, ScaffoldError, ScaffoldPlan
from abt.commands.scaffold.spec import MODIFY, RESOURCE_DIRS, build_system_prompt
from abt.commands.scaffold.tools import make_scaffold_tools as real_make_scaffold_tools

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


class _AlwaysRead(set):
    """Stand-in for ``make_scaffold_tools``'s read-path set: every path counts as read, so tests unrelated to
    the read-before-edit guard don't have to enumerate every path their mocked plan touches."""

    def __contains__(self, _key: object) -> bool:
        return True


@pytest.fixture(autouse=True)
def _assume_every_overwrite_was_read_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "abt.commands.scaffold.engine.make_scaffold_tools",
        lambda root, allowed_dirs: ([], _AlwaysRead()),
    )


def _write_profiles(root: Path) -> None:
    (root / "profiles.yaml").write_text(
        "default:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: bedrock_converse:eu.anthropic.claude-haiku-4-5-20251001-v1:0\n"
        "      region: eu-central-1\n"
    )


def _minimal_project(tmp_path: Path) -> Path:
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    return tmp_path


def _existing_greeter(root: Path) -> None:
    (root / "agents").mkdir()
    (root / "agents" / "greeter.md").write_text("---\ndescription: Greets people.\n---\n\nSay hello.\n")
    (root / "prompts").mkdir()
    (root / "prompts" / "greet_task.md").write_text("Greet the user.\n")


_CHANGED_PLAN = ScaffoldPlan(
    edits=[
        FileEdit(path="agents/greeter.md", old="description: Greets people.", new="description: Greets people warmly."),
        FileEdit(path="agents/greeter.md", old="Say hello.", new="Say hello enthusiastically."),
    ],
    summary="Made the greeter warmer.",
)

_BROKEN_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="agents/greeter.md",
            content="---\ndescription: broken\nretrievers: [missing_retriever]\n---\n\nBroken.\n",
        ),
    ],
    summary="broken",
)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_applies_with_force_no_confirm_needed(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = _CHANGED_PLAN

    result = await modify_from_prompt(root, "make the greeter warmer", auto_approve=True)

    assert result.applied
    assert [p.name for p in result.overwritten] == ["greeter.md"]
    assert result.created == []
    assert "warmly" in (root / "agents" / "greeter.md").read_text()
    assert result.summary == "Made the greeter warmer."


async def test_modify_requires_auto_approve_or_confirm(tmp_path: Path) -> None:
    with pytest.raises(ScaffoldError, match="requires auto_approve"):
        await modify_from_prompt(tmp_path, "make the greeter warmer")


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_declined_confirmation_restores_original(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    original = (root / "agents" / "greeter.md").read_text()
    mock_invoke.return_value = _CHANGED_PLAN

    result = await modify_from_prompt(root, "make the greeter warmer", confirm=lambda _summary: False)

    assert not result.applied
    assert result.written == []
    assert (root / "agents" / "greeter.md").read_text() == original
    mock_invoke.assert_awaited_once()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_accepted_confirmation_applies_and_shows_a_diff(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = _CHANGED_PLAN
    seen_summary: list[str] = []

    def _confirm(summary: str) -> bool:
        seen_summary.append(summary)
        return True

    result = await modify_from_prompt(root, "make the greeter warmer", confirm=_confirm)

    assert result.applied
    assert len(seen_summary) == 1
    assert "greeter.md" in seen_summary[0]
    assert "warmly" in (root / "agents" / "greeter.md").read_text()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_can_create_a_new_file_alongside_an_overwrite(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    plan = ScaffoldPlan(
        files=[
            GeneratedFile(path="prompts/greet_task_es.md", content="Saluda al usuario en espanol.\n"),
        ],
        edits=[
            FileEdit(
                path="agents/greeter.md",
                old="description: Greets people.",
                new="description: Greets people, now bilingual.",
            ),
            FileEdit(path="agents/greeter.md", old="Say hello.", new="Say hello in English and Spanish."),
        ],
        summary="Added a Spanish greeting prompt.",
    )
    mock_invoke.return_value = plan

    result = await modify_from_prompt(root, "make the greeter bilingual", auto_approve=True)

    assert result.applied
    assert [p.name for p in result.overwritten] == ["greeter.md"]
    assert [p.name for p in result.created] == ["greet_task_es.md"]
    assert (root / "prompts" / "greet_task_es.md").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_restores_everything_after_exhausting_repair_attempts(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    original = (root / "agents" / "greeter.md").read_text()
    mock_invoke.return_value = _BROKEN_PLAN

    with pytest.raises(ScaffoldError, match="abt modify failed"):
        await modify_from_prompt(root, "break the agent", auto_approve=True, max_attempts=2)

    assert (root / "agents" / "greeter.md").read_text() == original
    assert mock_invoke.await_count == 2


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_retries_with_compile_error_then_succeeds(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.side_effect = [_BROKEN_PLAN, _CHANGED_PLAN]

    result = await modify_from_prompt(root, "make the greeter warmer", auto_approve=True, max_attempts=2)

    assert mock_invoke.await_count == 2
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    assert "Previous attempt failed" in second_call_messages[-1].content
    assert result.applied
    assert result.summary == "Made the greeter warmer."


_UNRESOLVABLE_SOURCE_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="sources/turkey_cron_trigger.yaml",
            content="name: turkey_cron_trigger\ntype: local\ndescription: not a real source type\n",
        ),
    ],
    summary="Added a bogus source.",
)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_retries_when_source_type_has_no_provider(mock_invoke, _mock_model, tmp_path: Path) -> None:
    """``type: local`` is a valid exposure type but not a source type — compile alone
    doesn't catch this, so modify must (mirrors the same guard in ``abt create``)."""
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.side_effect = [_UNRESOLVABLE_SOURCE_PLAN, _CHANGED_PLAN]

    result = await modify_from_prompt(root, "add a cron source to the greeter agent", auto_approve=True, max_attempts=2)

    assert mock_invoke.await_count == 2
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    assert "no registered source provider" in second_call_messages[-1].content
    assert not (root / "sources").exists()
    assert result.applied
    assert result.summary == "Made the greeter warmer."


async def test_modify_rejects_empty_prompt(tmp_path: Path) -> None:
    with pytest.raises(ScaffoldError, match="empty"):
        await modify_from_prompt(tmp_path, "   ", auto_approve=True)


async def test_modify_rejects_non_positive_max_attempts(tmp_path: Path) -> None:
    with pytest.raises(ScaffoldError, match="max_attempts must be >= 1"):
        await modify_from_prompt(tmp_path, "change something", auto_approve=True, max_attempts=0)


async def test_modify_rejects_non_positive_timeout(tmp_path: Path) -> None:
    with pytest.raises(ScaffoldError, match="timeout_seconds must be > 0"):
        await modify_from_prompt(tmp_path, "change something", auto_approve=True, timeout_seconds=0)


async def test_modify_wraps_missing_profile_as_modify_error(tmp_path: Path) -> None:
    root = tmp_path
    (root / "abt.yaml").write_text("profile: default\n")
    with pytest.raises(ScaffoldError, match="No usable model profile"):
        await modify_from_prompt(root, "change something", auto_approve=True)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_allow_python_can_write_and_compile_a_provider_file(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    plan = ScaffoldPlan(
        files=[
            GeneratedFile(
                path="providers/my_source.py",
                content=(
                    "from abt.sources.registry import source_provider\n\n\n"
                    '@source_provider("static_text")\n'
                    "def static_text_source(*, credentials, config):\n"
                    '    return str(config.get("text", ""))\n'
                ),
            ),
        ],
        summary="Added a static_text source provider.",
    )
    mock_invoke.return_value = plan

    result = await modify_from_prompt(root, "add a static text source provider", auto_approve=True, allow_python=True)

    assert result.applied
    assert [p.name for p in result.created] == ["my_source.py"]
    assert (root / "providers" / "my_source.py").exists()


@patch("abt.commands.scaffold.engine.create_model", side_effect=ValueError("model_id has no provider prefix"))
async def test_modify_wraps_create_model_value_error(_mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    with pytest.raises(ScaffoldError, match="No usable model profile"):
        await modify_from_prompt(root, "change something", auto_approve=True)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_restores_on_an_interruption_mid_attempt(mock_invoke, _mock_model, tmp_path: Path) -> None:
    """A KeyboardInterrupt (or task cancellation) between the write and the next loop
    iteration must not leave the project holding an uncommitted write (the finally block restores it)."""
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    original = (root / "agents" / "greeter.md").read_text()
    mock_invoke.return_value = _CHANGED_PLAN

    with patch("abt.commands.compile.compile_project", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            await modify_from_prompt(root, "make the greeter warmer", auto_approve=True)

    assert (root / "agents" / "greeter.md").read_text() == original


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_rejects_a_plan_path_that_is_an_existing_directory(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """A plan entry whose path resolves to an existing directory (not a file) must fail
    cleanly as a ScaffoldError, not crash with a raw IsADirectoryError from `_snapshot`
    (which calls `Path.read_bytes()` unconditionally on anything `Path.exists()`)."""
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    (root / "agents" / "weird_dir").mkdir()
    plan = ScaffoldPlan(files=[GeneratedFile(path="agents/weird_dir", content="not actually a directory")], summary="x")
    mock_invoke.return_value = plan

    with pytest.raises(ScaffoldError, match="existing directory"):
        await modify_from_prompt(root, "do something weird", auto_approve=True, max_attempts=1)

    assert (root / "agents" / "weird_dir").is_dir()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_asks_a_clarifying_question_then_applies_the_answer(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    question_plan = ScaffoldPlan(clarifying_question="Which agent do you mean — greeter or another one?", summary="")
    mock_invoke.side_effect = [question_plan, _CHANGED_PLAN]
    asked: list[str] = []

    def _ask(question: str) -> str:
        asked.append(question)
        return "the greeter agent"

    result = await modify_from_prompt(root, "make it warmer", auto_approve=True, max_attempts=2, ask=_ask)

    assert asked == ["Which agent do you mean — greeter or another one?"]
    assert result.applied
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    user_message = second_call_messages[-1].content
    assert "Clarifications so far" in user_message
    assert "the greeter agent" in user_message
    # the resource listing must not have been clobbered by the Q&A bookkeeping
    assert "greeter" in user_message


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_without_ask_tells_the_model_to_guess_instead_of_asking_again(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    question_plan = ScaffoldPlan(clarifying_question="Which agent do you mean?", summary="")
    mock_invoke.side_effect = [question_plan, _CHANGED_PLAN]

    result = await modify_from_prompt(root, "make it warmer", auto_approve=True, max_attempts=2)

    assert result.applied
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    user_message = second_call_messages[-1].content
    assert "no one is available to answer" in user_message


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_clarifying_questions_do_not_consume_max_attempts(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    question_plan = ScaffoldPlan(clarifying_question="Which agent do you mean?", summary="")
    # More question rounds than max_attempts would allow as real attempts — proves a
    # question round isn't charged against the attempt budget.
    mock_invoke.side_effect = [question_plan, question_plan, question_plan, _CHANGED_PLAN]

    result = await modify_from_prompt(
        root, "make it warmer", auto_approve=True, max_attempts=1, ask=lambda _q: "the greeter"
    )

    assert result.applied
    assert mock_invoke.await_count == 4


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_gives_up_if_the_model_only_ever_asks(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = ScaffoldPlan(clarifying_question="Which agent?", summary="")

    with pytest.raises(ScaffoldError, match="clarifying questions"):
        await modify_from_prompt(
            root, "make it warmer", auto_approve=True, max_attempts=2, ask=lambda _q: "the greeter"
        )

    # nothing was ever written, so nothing needs restoring, but the project must be untouched
    assert (root / "agents" / "greeter.md").read_text() == ("---\ndescription: Greets people.\n---\n\nSay hello.\n")


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_refuses_to_overwrite_a_file_never_read_in_full(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A "full new content" claim for an existing file is only trustworthy if
    read_project_file was actually called for it first; otherwise the model could rewrite a file from its
    name alone."""
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", lambda root, allowed_dirs: ([], {}))
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    original = (root / "agents" / "greeter.md").read_text()
    mock_invoke.return_value = _CHANGED_PLAN

    with pytest.raises(ScaffoldError, match="abt modify failed"):
        await modify_from_prompt(root, "make the greeter warmer", auto_approve=True, max_attempts=1)

    assert (root / "agents" / "greeter.md").read_text() == original


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_allows_overwriting_a_file_read_in_full(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "abt.commands.scaffold.engine.make_scaffold_tools",
        lambda root, allowed_dirs: ([], {"agents/greeter.md"}),
    )
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = _CHANGED_PLAN

    result = await modify_from_prompt(root, "make the greeter warmer", auto_approve=True)

    assert result.applied
    assert "warmly" in (root / "agents" / "greeter.md").read_text()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_does_not_require_a_read_for_a_brand_new_file(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-before-overwrite guard only applies to files that already exist —
    a new file has nothing to have silently truncated."""
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", lambda root, allowed_dirs: ([], {}))
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    plan = ScaffoldPlan(files=[GeneratedFile(path="prompts/new_task.md", content="Do the new thing.\n")], summary="x")
    mock_invoke.return_value = plan

    result = await modify_from_prompt(root, "add a new prompt", auto_approve=True)

    assert result.applied
    assert (root / "prompts" / "new_task.md").read_text() == "Do the new thing.\n"


def test_build_system_prompt_var_default_rule_covers_sources_and_exposures(tmp_path: Path) -> None:
    """Same guardrail as abt create's own test: the var() default rule must cover a
    source's/exposure's config:, not just prompts/*.md — a trigger-fed var like
    channel_id/thread_ts is just as likely to end up there without a default."""
    prompt = build_system_prompt(tmp_path, MODIFY, RESOURCE_DIRS)
    assert "source's/exposure's config" in prompt
    assert "channel_id" in prompt


def _read_all(tools, path: str) -> None:
    """Read *path* with the real read_project_file tool, following each footer to the end of the file."""
    import re

    read = next(t for t in tools if t.name == "read_project_file")
    offset = 1
    while True:
        out = read.invoke({"path": path, "offset": offset})
        match = re.search(r"offset=(\d+) to continue", out)
        if match is None:
            return
        offset = int(match.group(1))


def _reading_then_returning(plan: ScaffoldPlan, *paths: str):
    """A stand-in for the model call that reads each path with the real tools, then returns *plan*."""

    async def _call(_model, _messages, _schema, tools, **_kwargs):
        for path in paths:
            _read_all(tools, path)
        return plan

    return _call


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_edits_a_file_longer_than_one_read(mock_invoke, _mock_model, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", real_make_scaffold_tools)
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    long_brief = "Prose line the author wrote.\n" * 800 + "Say hello politely.\n"
    (root / "prompts" / "long_brief.md").write_text(long_brief)
    plan = ScaffoldPlan(
        edits=[FileEdit(path="prompts/long_brief.md", old="Say hello politely.", new="Say hello warmly.")],
        summary="x",
    )
    mock_invoke.side_effect = _reading_then_returning(plan, "prompts/long_brief.md")

    result = await modify_from_prompt(root, "warmer", auto_approve=True)

    assert result.applied
    assert (root / "prompts" / "long_brief.md").read_text() == long_brief.replace("politely", "warmly")


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_accepts_a_path_read_through_a_dot_prefix(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", real_make_scaffold_tools)
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    plan = ScaffoldPlan(
        edits=[FileEdit(path="agents/greeter.md", old="Say hello.", new="Say hello warmly.")], summary="x"
    )
    mock_invoke.side_effect = _reading_then_returning(plan, "./agents/greeter.md")

    result = await modify_from_prompt(root, "warmer", auto_approve=True)

    assert result.applied
    assert "Say hello warmly." in (root / "agents" / "greeter.md").read_text()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_accepts_an_edit_to_a_file_that_ends_in_an_ellipsis(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", real_make_scaffold_tools)
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    (root / "prompts" / "greet_task.md").write_text("Greet the user, then wait for a reply...\n")
    plan = ScaffoldPlan(edits=[FileEdit(path="prompts/greet_task.md", old="then wait", new="then pause")], summary="x")
    mock_invoke.side_effect = _reading_then_returning(plan, "prompts/greet_task.md")

    result = await modify_from_prompt(root, "pause first", auto_approve=True)

    assert result.applied
    assert (root / "prompts" / "greet_task.md").read_text() == "Greet the user, then pause for a reply...\n"


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_refuses_a_plan_that_changes_nothing(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = ScaffoldPlan(
        edits=[FileEdit(path="agents/greeter.md", old="Say hello.", new="Say hello.")], summary="x"
    )

    with pytest.raises(ScaffoldError, match="changes nothing"):
        await modify_from_prompt(root, "make it nicer", auto_approve=True, max_attempts=1)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_leaves_the_project_untouched_until_the_change_is_approved(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = _CHANGED_PLAN
    seen_during_review: dict[str, str] = {}

    def confirm(_summary: str) -> bool:
        seen_during_review["greeter"] = (root / "agents" / "greeter.md").read_text()
        return False

    result = await modify_from_prompt(root, "make the greeter warmer", confirm=confirm, max_attempts=1)

    assert not result.applied
    assert "warmly" not in seen_during_review["greeter"]
    assert (root / "agents" / "greeter.md").read_text() == "---\ndescription: Greets people.\n---\n\nSay hello.\n"


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_refuses_to_apply_over_a_file_changed_during_review(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = _CHANGED_PLAN

    def confirm(_summary: str) -> bool:
        (root / "agents" / "greeter.md").write_text("the user's own edit\n")
        return True

    with pytest.raises(ScaffoldError, match="changed while the plan was under review") as excinfo:
        await modify_from_prompt(root, "make the greeter warmer", confirm=confirm, max_attempts=1)

    assert excinfo.value.code == "E_MODIFY_STALE"

    assert (root / "agents" / "greeter.md").read_text() == "the user's own edit\n"


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_without_ask_does_not_consume_an_attempt(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    question = ScaffoldPlan(clarifying_question="Which agent do you mean?", summary="")
    mock_invoke.side_effect = [question, _CHANGED_PLAN]

    result = await modify_from_prompt(root, "make it warmer", auto_approve=True, ask=None, max_attempts=1)

    assert result.applied
    assert result.attempts == 1


def test_format_change_summary_shows_every_hunk_of_a_long_file(tmp_path: Path) -> None:
    from abt.commands.scaffold.plan import format_change_summary
    from abt.commands.scaffold.stage import PlannedChange

    root = tmp_path.resolve()
    old_lines = [f"line {i}" for i in range(100)]
    new_lines = list(old_lines)
    for i in (10, 60, 90):
        new_lines[i] = f"CHANGED {i}"
    change = PlannedChange(
        target=root / "agents" / "notes.md",
        original=("\n".join(old_lines) + "\n").encode(),
        new="\n".join(new_lines) + "\n",
    )

    summary = format_change_summary([change], root)

    assert "CHANGED 90" in summary
    assert "more lines" not in summary


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_keeps_crlf_line_endings_when_an_edit_spans_lines(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch
) -> None:
    """The model reads LF-normalized text, so a multi-line `old` must still match a CRLF file."""
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", real_make_scaffold_tools)
    root = _minimal_project(tmp_path)
    (root / "agents").mkdir()
    (root / "agents" / "a.md").write_bytes(b"---\r\ndescription: Greets.\r\n---\r\n\r\nSay hello.\r\n")
    plan = ScaffoldPlan(
        edits=[FileEdit(path="agents/a.md", old="description: Greets.\n---", new="description: Greets warmly.\n---")],
        summary="x",
    )
    mock_invoke.side_effect = _reading_then_returning(plan, "agents/a.md")

    result = await modify_from_prompt(root, "warmer", auto_approve=True)

    assert result.applied
    assert (root / "agents" / "a.md").read_bytes() == b"---\r\ndescription: Greets warmly.\r\n---\r\n\r\nSay hello.\r\n"


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_refuses_to_edit_an_existing_python_file_unless_allowed(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr("abt.commands.scaffold.engine.make_scaffold_tools", real_make_scaffold_tools)
    root = _minimal_project(tmp_path)
    (root / "tools").mkdir()
    (root / "tools" / "helper.py").write_text("LIMIT = 1\n")
    plan = ScaffoldPlan(edits=[FileEdit(path="tools/helper.py", old="LIMIT = 1", new="LIMIT = 2")], summary="x")
    mock_invoke.side_effect = _reading_then_returning(plan, "tools/helper.py")

    with pytest.raises(ScaffoldError, match="--allow-python"):
        await modify_from_prompt(root, "raise the limit", auto_approve=True, max_attempts=1)

    assert (root / "tools" / "helper.py").read_text() == "LIMIT = 1\n"


def test_modify_prompt_says_files_cannot_be_deleted(tmp_path: Path) -> None:
    assert "cannot delete or rename files" in build_system_prompt(tmp_path, MODIFY, RESOURCE_DIRS)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_names_the_last_question_when_the_model_keeps_asking(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """The user can only act on the question, so the give-up message has to carry it."""
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = ScaffoldPlan(clarifying_question="Which greeting should change?", summary="")

    with pytest.raises(ScaffoldError, match="Which greeting should change\\?"):
        await modify_from_prompt(root, "make it nicer", auto_approve=True, max_attempts=1, ask=lambda _q: "")


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_passes_on_why_the_model_returned_no_changes(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = ScaffoldPlan(summary="Deleting files is not something I can do.")

    with pytest.raises(ScaffoldError, match="Deleting files is not something I can do") as excinfo:
        await modify_from_prompt(root, "delete the greeter", auto_approve=True, max_attempts=3)

    assert excinfo.value.code == "E_MODIFY_NOTHING_TO_DO"
    assert mock_invoke.await_count == 1  # an explained "no change" is an answer, not a failed attempt


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_reports_a_failed_write_as_io_not_as_a_stale_project(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    from abt.commands.scaffold.stage import StageError

    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.return_value = _CHANGED_PLAN

    with patch(
        "abt.commands.scaffold.engine.apply_changes", side_effect=StageError("disk full", code="E_SCAFFOLD_STAGE")
    ):
        with pytest.raises(ScaffoldError, match="disk full") as excinfo:
            await modify_from_prompt(root, "make the greeter warmer", auto_approve=True, max_attempts=1)

    assert excinfo.value.code == "E_MODIFY_IO"


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_modify_retries_an_empty_plan_that_comes_with_no_explanation(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """A bare empty plan looks like a glitch, so it still gets another attempt."""
    root = _minimal_project(tmp_path)
    _existing_greeter(root)
    mock_invoke.side_effect = [ScaffoldPlan(), _CHANGED_PLAN]

    result = await modify_from_prompt(root, "make the greeter warmer", auto_approve=True, max_attempts=3)

    assert result.applied
    assert result.attempts == 2


def test_prompts_tell_the_model_to_explain_an_empty_plan(tmp_path: Path) -> None:
    prompt = build_system_prompt(tmp_path, MODIFY, RESOURCE_DIRS)

    assert "Never return an empty plan without that explanation" in prompt
