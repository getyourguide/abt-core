"""Unit tests for :mod:`abt.commands.create`."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from abt.commands.create import create_from_prompt
from abt.commands.scaffold.plan import GeneratedFile, ScaffoldError, ScaffoldPlan, plan_changes
from abt.commands.scaffold.spec import CREATE, RESOURCE_DIRS, build_system_prompt
from abt.commands.scaffold.stage import apply_changes, revert_staged


def _write_files(root: Path, files: list[GeneratedFile], allowed_dirs: tuple[str, ...]) -> list[Path]:
    changes = plan_changes(root, CREATE, ScaffoldPlan(files=files), allowed_dirs, set(), allow_python=False)
    apply_changes([c for c in changes if c.changed])
    return [c.target for c in changes]


pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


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


_VALID_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="agents/greeter.md",
            content="---\ndescription: Greets people.\n---\n\nSay hello.\n",
        ),
        GeneratedFile(path="prompts/greet_task.md", content="Greet the user.\n"),
    ],
    summary="Added a greeter agent.",
)

_BROKEN_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="agents/broken.md",
            content="---\ndescription: broken\nretrievers: [missing_retriever]\n---\n\nBroken.\n",
        ),
    ],
    summary="broken",
)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_writes_files_and_compiles(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _VALID_PLAN

    result = await create_from_prompt(root, "add a greeter agent", auto_approve=True)

    assert result.applied
    assert {p.relative_to(root).as_posix() for p in result.written} == {
        "agents/greeter.md",
        "prompts/greet_task.md",
    }
    assert result.summary == "Added a greeter agent."
    assert "greeter" in result.manifest.agents
    mock_invoke.assert_awaited_once()


_CRON_TRIGGER_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="agents/greeter.md",
            content="---\ndescription: Greets people.\n---\n\nSay hello.\n",
        ),
        GeneratedFile(path="prompts/greet_task.md", content="Greet the user.\n"),
        GeneratedFile(
            path="workflows/greet.yaml",
            content="description: Greets on a daily schedule.\ntrigger: daily_greet\nsteps: [greeter]\n",
        ),
        GeneratedFile(
            path="triggers/daily_greet.yaml",
            content='name: daily_greet\ntype: cron\nenabled: true\nconfig:\n  schedule: "0 9 * * *"\n',
        ),
    ],
    summary="Added a greeter agent with a daily cron trigger.",
)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_writes_cron_trigger_and_compiles(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _CRON_TRIGGER_PLAN

    result = await create_from_prompt(
        root, "add a cron trigger that fires this agent daily at 9am UTC", auto_approve=True
    )

    assert result.applied
    assert result.manifest.workflows["greet"].trigger.ref == "daily_greet"
    assert result.manifest.triggers["daily_greet"].config == {"schedule": "0 9 * * *"}


_FULL_WORKFLOW_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="agents/summarizer.md",
            content=(
                "---\ndescription: Summarizes a Slack thread.\n"
                "transformers: [slackify]\n"
                "---\n\nSummarize what you're given.\n"
            ),
        ),
        GeneratedFile(
            path="workflows/summarize_thread.yaml",
            content=(
                "description: Summarize a Slack thread and reply in the same thread.\n"
                "trigger:\n  slack_watch:\n    vars:\n"
                '      channel_id: "{{ event.scope_id }}"\n      thread_ts: "{{ event.thread_id }}"\n'
                "edges:\n  - [START, slack_thread]\n  - [slack_thread, summarizer]\n"
                "  - [summarizer, slack_reply]\n  - [slack_reply, END]\n"
            ),
        ),
        GeneratedFile(
            path="prompts/summarize_thread.md",
            content="Summarize this Slack thread in three bullet points:\n\n{{ source('slack_thread') }}\n",
        ),
        GeneratedFile(
            path="prompts/slack_format.md",
            content="Rewrite the text above as a short Slack-formatted message.\n",
        ),
        GeneratedFile(
            path="sources/slack_thread.yaml",
            content=(
                "name: slack_thread\ntype: slack_thread\ncredentials: slack\nconfig:\n"
                "  channel_id: \"{{ var('channel_id', 'C0EXAMPLE01') }}\"\n"
                "  thread_ts: \"{{ var('thread_ts', '0') }}\"\n"
            ),
        ),
        GeneratedFile(
            path="exposures/slack_reply.yaml",
            content=(
                "name: slack_reply\ntype: slack\ncredentials: slack\nconfig:\n"
                "  channel_id: \"{{ var('channel_id', 'C0EXAMPLE01') }}\"\n"
                "  thread_ts: \"{{ var('thread_ts', '') }}\"\n"
            ),
        ),
        GeneratedFile(
            path="transformers/slackify.yaml",
            content="name: slackify\ntype: llm_rewrite\nprompt: slack_format\n",
        ),
        GeneratedFile(
            path="triggers/slack_watch.yaml",
            content=(
                "name: slack_watch\ntype: slack\nenabled: true\ncredentials: slack\nconfig:\n"
                "  channel_ids: [C0EXAMPLE01]\n  events: [message]\n"
            ),
        ),
    ],
    summary="Slack thread summarizer that replies in-thread, triggered on new messages.",
)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_writes_full_workflow_and_compiles(mock_invoke, _mock_model, tmp_path: Path) -> None:
    """End-to-end check of the workflow-order guidance in the scaffold system prompt:
    trigger -> source -> prompt (source() call) -> agent -> transformer -> exposure,
    with trigger vars reused by both the source and the exposure so a reply lands back
    in the thread the trigger fired from. Regression guard for the shape described in
    the "Worked example 2" in ``scaffold/layout_spec.md``."""
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _FULL_WORKFLOW_PLAN

    result = await create_from_prompt(
        root,
        "read slack messages, summarize them, format for slack, and reply in the same thread",
        auto_approve=True,
    )

    assert result.applied
    agent = result.manifest.agents["summarizer"]
    workflow = result.manifest.workflows["summarize_thread"]
    assert workflow.trigger.ref == "slack_watch"
    assert workflow.trigger.vars == {"channel_id": "{{ event.scope_id }}", "thread_ts": "{{ event.thread_id }}"}
    assert result.manifest.triggers["slack_watch"].config == {"channel_ids": ["C0EXAMPLE01"], "events": ["message"]}
    assert any(ref.ref == "slackify" for ref in agent.transformers)
    assert "slack_reply" in result.manifest.exposures
    from abt.workflows import resolve_workflow_node_kinds

    node_kinds = resolve_workflow_node_kinds(
        workflow,
        known_agents=set(result.manifest.agents),
        known_sources=set(result.manifest.sources),
        known_exposures=set(result.manifest.exposures),
    )
    assert node_kinds["slack_reply"] == "exposure"


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_refuses_existing_file(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    (root / "agents").mkdir()
    (root / "agents" / "greeter.md").write_text("---\ndescription: existing\n---\n\nOriginal.\n")
    original = (root / "agents" / "greeter.md").read_text()
    mock_invoke.return_value = _VALID_PLAN

    with pytest.raises(ScaffoldError, match="already exists"):
        await create_from_prompt(root, "add a greeter agent", max_attempts=1, auto_approve=True)

    # Untouched: the pre-existing file was never overwritten, and nothing else survives.
    assert (root / "agents" / "greeter.md").read_text() == original
    assert not (root / "prompts").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_writes_nothing_when_a_later_file_in_the_plan_collides(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """A collision on the LAST file in a plan must not leave earlier files in that
    same plan written to disk — all-or-nothing per attempt, not first-come-first-write."""
    root = _minimal_project(tmp_path)
    (root / "prompts").mkdir()
    (root / "prompts" / "greet_task.md").write_text("Existing prompt.\n")
    mock_invoke.return_value = _VALID_PLAN  # collides last: agent, then prompts/greet_task.md

    with pytest.raises(ScaffoldError, match="already exists"):
        await create_from_prompt(root, "add a greeter agent", max_attempts=1, auto_approve=True)

    assert not (root / "agents" / "greeter.md").exists()


def test_write_files_reports_every_collision_in_one_pass(tmp_path: Path) -> None:
    """Two colliding files in the same plan must both be reported together, not just
    the first — otherwise a retry fixes one and immediately hits the other unreported."""
    root = _minimal_project(tmp_path)
    (root / "agents").mkdir()
    (root / "agents" / "one.md").write_text("existing one")
    (root / "agents" / "two.md").write_text("existing two")
    files = [
        GeneratedFile(path="agents/one.md", content="new one"),
        GeneratedFile(path="agents/two.md", content="new two"),
    ]

    with pytest.raises(ScaffoldError) as excinfo:
        _write_files(root, files, RESOURCE_DIRS)

    assert "agents/one.md" in str(excinfo.value)
    assert "agents/two.md" in str(excinfo.value)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_cleans_up_after_exhausting_repair_attempts(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _BROKEN_PLAN

    with pytest.raises(ScaffoldError, match="abt create failed"):
        await create_from_prompt(root, "add a broken agent", max_attempts=2, auto_approve=True)

    # Every attempt's files were rolled back — nothing generated survives a final failure.
    assert not (root / "agents" / "broken.md").exists()
    assert mock_invoke.await_count == 2


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_retries_with_compile_error_then_succeeds(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.side_effect = [_BROKEN_PLAN, _VALID_PLAN]

    result = await create_from_prompt(root, "add a greeter agent", max_attempts=2, auto_approve=True)

    assert mock_invoke.await_count == 2
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    user_message = second_call_messages[-1].content
    assert "Previous attempt failed" in user_message
    assert result.summary == "Added a greeter agent."


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_retries_after_name_collision_and_succeeds(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """A collision isn't a dead end — it's fed back to the model like any other
    failure, and a plan with a different (non-colliding) name succeeds on retry."""
    root = _minimal_project(tmp_path)
    (root / "agents").mkdir()
    (root / "agents" / "greeter.md").write_text("---\ndescription: existing\n---\n\nOriginal.\n")
    renamed_plan = ScaffoldPlan(
        files=[
            GeneratedFile(
                path="agents/greeter2.md",
                content="---\ndescription: Greets people.\n---\n\nHi.\n",
            ),
            GeneratedFile(path="prompts/greet2_task.md", content="Greet the user.\n"),
        ],
        summary="Added a second greeter agent.",
    )
    mock_invoke.side_effect = [_VALID_PLAN, renamed_plan]  # first attempt collides on agents/greeter.md

    result = await create_from_prompt(root, "add another greeter agent", max_attempts=2, auto_approve=True)

    assert mock_invoke.await_count == 2
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    assert "already exists" in second_call_messages[-1].content
    assert {p.name for p in result.written} == {"greeter2.md", "greet2_task.md"}


_UNRESOLVABLE_SOURCE_PLAN = ScaffoldPlan(
    files=[
        GeneratedFile(
            path="agents/greeter.md",
            content="---\ndescription: Greets people.\n---\n\nSay hello.\n",
        ),
        GeneratedFile(path="prompts/greet_task.md", content="Greet the user.\n"),
        GeneratedFile(
            path="sources/turkey_cron_trigger.yaml",
            content="name: turkey_cron_trigger\ntype: local\ndescription: not a real source type\n",
        ),
    ],
    summary="Added a greeter agent with a bogus source.",
)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_retries_when_source_type_has_no_provider(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """``type: local`` is a valid exposure type but not a source type — compile alone
    doesn't catch this (it never resolves provider types), so create must."""
    root = _minimal_project(tmp_path)
    mock_invoke.side_effect = [_UNRESOLVABLE_SOURCE_PLAN, _VALID_PLAN]

    result = await create_from_prompt(root, "add a greeter agent with a cron source", max_attempts=2, auto_approve=True)

    assert mock_invoke.await_count == 2
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    user_message = second_call_messages[-1].content
    assert "no registered source provider" in user_message
    assert not (root / "sources").exists()
    assert result.summary == "Added a greeter agent."


async def test_create_from_prompt_rejects_empty_prompt(tmp_path: Path) -> None:
    with pytest.raises(ScaffoldError, match="empty"):
        await create_from_prompt(tmp_path, "   ")


def test_write_files_rejects_duplicate_paths_in_the_same_plan(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    files = [
        GeneratedFile(path="agents/dup.md", content="a"),
        GeneratedFile(path="agents/dup.md", content="b"),
    ]

    with pytest.raises(ScaffoldError, match="Duplicate file"):
        _write_files(root, files, RESOURCE_DIRS)

    assert not (root / "agents" / "dup.md").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_removes_directories_it_created_on_failure(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """Rollback must not leave a now-empty agents/ dir behind — the project should look
    exactly as it did before a failed attempt, not just lack files."""
    root = _minimal_project(tmp_path)
    assert not (root / "agents").exists()
    mock_invoke.return_value = _BROKEN_PLAN  # only writes agents/broken.md

    with pytest.raises(ScaffoldError, match="abt create failed"):
        await create_from_prompt(root, "add a broken agent", max_attempts=1, auto_approve=True)

    assert not (root / "agents").exists()


async def test_create_from_prompt_rejects_non_positive_max_attempts(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    with pytest.raises(ScaffoldError, match="max_attempts must be >= 1"):
        await create_from_prompt(root, "add a greeter agent", max_attempts=0)


async def test_create_from_prompt_wraps_missing_profile_as_create_error(tmp_path: Path) -> None:
    # No profiles.yaml at all: get_profile() raises ProfileError, which must surface
    # as a ScaffoldError (a clear, actionable message), not leak the raw AbtError.
    root = tmp_path
    (root / "abt.yaml").write_text("profile: default\n")
    with pytest.raises(ScaffoldError, match="No usable model profile"):
        await create_from_prompt(root, "add a greeter agent", auto_approve=True)


async def test_create_from_prompt_rejects_unknown_skip_dir(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    with pytest.raises(ScaffoldError, match="invalid"):
        await create_from_prompt(root, "add a greeter agent", skip_dirs=frozenset({"nope"}), auto_approve=True)


async def test_create_from_prompt_rejects_skipping_agents(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    with pytest.raises(ScaffoldError, match="invalid"):
        await create_from_prompt(root, "add a greeter agent", skip_dirs=frozenset({"agents"}), auto_approve=True)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_enforces_skip_dirs_even_if_model_ignores_them(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """--no-test (skip_dirs={"tests"}) must reject a plan that writes under tests/,
    even though the model was told not to — the flag is enforced, not just advisory."""
    root = _minimal_project(tmp_path)
    plan_with_test_anyway = ScaffoldPlan(
        files=[*_VALID_PLAN.files, GeneratedFile(path="tests/greet.yaml", content="agents: []\n")],
        summary="x",
    )
    mock_invoke.return_value = plan_with_test_anyway

    with pytest.raises(ScaffoldError, match="tests/greet.yaml"):
        await create_from_prompt(
            root, "add a greeter agent", max_attempts=1, skip_dirs=frozenset({"tests"}), auto_approve=True
        )

    assert not (root / "tests").exists()


def test_build_system_prompt_names_excluded_dirs(tmp_path: Path) -> None:
    allowed = tuple(d for d in RESOURCE_DIRS if d not in {"tests", "triggers"})
    prompt = build_system_prompt(tmp_path, CREATE, allowed)

    assert "tests/" in prompt
    assert "triggers/" in prompt
    assert "excludes" in prompt


def test_build_system_prompt_documents_tools(tmp_path: Path) -> None:
    prompt = build_system_prompt(tmp_path, CREATE, RESOURCE_DIRS)
    assert "tools/<name>.py" in prompt
    assert "@tool" in prompt


def test_build_system_prompt_var_default_rule_covers_sources_and_exposures(tmp_path: Path) -> None:
    """The var() default rule must not be scoped to prompts/*.md alone — a source's or
    exposure's config: is just as likely to carry an undefaulted var (e.g. channel_id/
    thread_ts fed by a trigger's vars:), and a freshly scaffolded plan has no vars.yaml
    to fall back on."""
    prompt = build_system_prompt(tmp_path, CREATE, RESOURCE_DIRS)
    assert "source's/exposure's config" in prompt
    assert "channel_id" in prompt


def test_restore_never_removes_the_project_root_even_through_a_symlink(tmp_path: Path) -> None:
    """revert_staged climbs empty parent directories up to the root — it must stop exactly
    at the root and never rmdir it, even when the caller's root is a symlink (abt-core's
    own git-sync deployment pattern: a stable symlink pointing at a rotating real dir;
    see resolve_project_root's docstring)."""
    real_root = tmp_path / "real"
    real_root.mkdir()
    (real_root / "agents").mkdir()
    generated = real_root / "agents" / "greeter.md"
    generated.write_text("content")

    link_root = tmp_path / "link"
    link_root.symlink_to(real_root)

    revert_staged(link_root, {generated: None})

    assert real_root.is_dir(), "the project root itself must survive, not just its contents"
    assert not (real_root / "agents").exists()


@patch("abt.commands.scaffold.engine.create_model", side_effect=ValueError("model_id has no provider prefix"))
async def test_create_from_prompt_wraps_create_model_value_error(_mock_model, tmp_path: Path) -> None:
    # create_model raises plain ValueError for common misconfigurations (e.g. a model_id
    # with no provider: prefix) — that must surface as ScaffoldError too, not a raw traceback.
    root = _minimal_project(tmp_path)
    with pytest.raises(ScaffoldError, match="No usable model profile"):
        await create_from_prompt(root, "add a greeter agent", auto_approve=True)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_cleans_up_partial_write_on_os_error(mock_invoke, _mock_model, tmp_path: Path) -> None:
    """A physical write failure partway through a multi-file plan (disk error, blocked
    path, ...) must not leave earlier files in that plan on disk."""
    root = _minimal_project(tmp_path)
    # "triggers" exists as a plain file, so mkdir(parents=True) for a path under it
    # raises NotADirectoryError (a real OSError) once _write_files reaches that entry.
    (root / "triggers").write_text("not a directory")
    plan = ScaffoldPlan(
        files=[
            GeneratedFile(path="agents/one.md", content="one"),
            GeneratedFile(path="triggers/nested/two.yaml", content="two"),
        ],
        summary="x",
    )
    mock_invoke.return_value = plan

    with pytest.raises(ScaffoldError, match="Failed to write generated files"):
        await create_from_prompt(root, "add a greeter agent", max_attempts=1, auto_approve=True)

    assert not (root / "agents" / "one.md").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_retries_after_transient_model_error(mock_invoke, _mock_model, tmp_path: Path) -> None:
    """A transient LLM/provider error (timeout, rate limit, ...) on one attempt must be
    treated as a failed-and-retryable attempt, not abort the whole invocation."""
    root = _minimal_project(tmp_path)
    mock_invoke.side_effect = [TimeoutError("Structured LLM invocation timed out after 120s"), _VALID_PLAN]

    result = await create_from_prompt(root, "add a greeter agent", max_attempts=2, auto_approve=True)

    assert mock_invoke.await_count == 2
    assert result.summary == "Added a greeter agent."


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_timeout_seconds_controls_the_model_call(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """timeout_seconds is its own knob, not routing_timeout_seconds — abt create is a
    heavier generation call, a different concern from routing/discover's classification."""
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _VALID_PLAN

    await create_from_prompt(root, "add a greeter agent", max_attempts=1, timeout_seconds=45.0, auto_approve=True)

    assert mock_invoke.await_args.kwargs["timeout_seconds"] == 45.0


async def test_create_from_prompt_rejects_non_positive_timeout(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    with pytest.raises(ScaffoldError, match="timeout_seconds must be > 0"):
        await create_from_prompt(root, "add a greeter agent", timeout_seconds=0)


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_rejects_providers_dir_by_default(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    plan = ScaffoldPlan(
        files=[*_VALID_PLAN.files, GeneratedFile(path="providers/my_source.py", content="# stub")],
        summary="x",
    )
    mock_invoke.return_value = plan

    with pytest.raises(ScaffoldError, match="Refusing to write outside"):
        await create_from_prompt(root, "add a greeter agent with a custom source", max_attempts=1, auto_approve=True)

    assert not (root / "providers").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_allow_python_permits_providers_dir(mock_invoke, _mock_model, tmp_path: Path) -> None:
    root = _minimal_project(tmp_path)
    plan = ScaffoldPlan(
        files=[
            *_VALID_PLAN.files,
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
        summary="Added a greeter with a custom source provider.",
    )
    mock_invoke.return_value = plan

    result = await create_from_prompt(
        root, "add a greeter agent with a custom source", max_attempts=1, allow_python=True, auto_approve=True
    )

    assert (root / "providers" / "my_source.py").exists()
    assert {p.name for p in result.written} == {"greeter.md", "greet_task.md", "my_source.py"}


def test_build_system_prompt_documents_providers_only_when_allowed(tmp_path: Path) -> None:
    default_prompt = build_system_prompt(tmp_path, CREATE, RESOURCE_DIRS)
    assert "providers/<name>.py" not in default_prompt

    allowed_prompt = build_system_prompt(tmp_path, CREATE, RESOURCE_DIRS, allow_python=True)
    assert "providers/<name>.py" in allowed_prompt
    assert "last resort" in allowed_prompt


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_restores_writes_on_an_interruption_mid_attempt(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """A KeyboardInterrupt (or task cancellation) between a successful write and the
    next loop iteration must not leave newly-created files behind -- regression test
    for the finally-block discard mirroring the one added to abt modify."""
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _VALID_PLAN

    with patch("abt.commands.compile.compile_project", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            await create_from_prompt(root, "add a greeter agent", max_attempts=1, auto_approve=True)

    assert not (root / "agents" / "greeter.md").exists()
    assert not (root / "prompts").exists()


async def test_create_from_prompt_requires_auto_approve_or_confirm(tmp_path: Path) -> None:
    with pytest.raises(ScaffoldError, match="requires auto_approve"):
        await create_from_prompt(tmp_path, "add a greeter agent")


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_declined_confirmation_restores_everything(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _VALID_PLAN

    result = await create_from_prompt(root, "add a greeter agent", confirm=lambda _summary: False)

    assert not result.applied
    assert result.written == []
    assert result.manifest is None
    assert not (root / "agents" / "greeter.md").exists()
    assert not (root / "prompts").exists()
    mock_invoke.assert_awaited_once()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_accepted_confirmation_applies_and_shows_a_preview(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _VALID_PLAN
    seen_summary: list[str] = []

    def _confirm(summary: str) -> bool:
        seen_summary.append(summary)
        return True

    result = await create_from_prompt(root, "add a greeter agent", confirm=_confirm)

    assert result.applied
    assert len(seen_summary) == 1
    assert "agents/greeter.md" in seen_summary[0]
    assert "Say hello." in seen_summary[0]
    assert (root / "agents" / "greeter.md").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_asks_a_clarifying_question_then_applies_the_answer(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    question_plan = ScaffoldPlan(clarifying_question="Should this reuse the existing greeter agent?", summary="")
    mock_invoke.side_effect = [question_plan, _VALID_PLAN]
    asked: list[str] = []

    def _ask(question: str) -> str:
        asked.append(question)
        return "no, make a new one"

    result = await create_from_prompt(root, "add a greeter agent", auto_approve=True, max_attempts=2, ask=_ask)

    assert asked == ["Should this reuse the existing greeter agent?"]
    assert result.applied
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    user_message = second_call_messages[-1].content
    assert "Clarifications so far" in user_message
    assert "no, make a new one" in user_message


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_without_ask_tells_the_model_to_guess_instead_of_asking_again(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    question_plan = ScaffoldPlan(clarifying_question="Should this reuse the existing greeter agent?", summary="")
    mock_invoke.side_effect = [question_plan, _VALID_PLAN]

    result = await create_from_prompt(root, "add a greeter agent", auto_approve=True, max_attempts=2)

    assert result.applied
    second_call_messages = mock_invoke.await_args_list[1].args[1]
    user_message = second_call_messages[-1].content
    assert "no one is available to answer" in user_message


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_clarifying_questions_do_not_consume_max_attempts(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    question_plan = ScaffoldPlan(clarifying_question="Should this reuse the existing greeter agent?", summary="")
    # More question rounds than max_attempts would allow as real attempts — proves a
    # question round isn't charged against the attempt budget.
    mock_invoke.side_effect = [question_plan, question_plan, question_plan, _VALID_PLAN]

    result = await create_from_prompt(
        root, "add a greeter agent", auto_approve=True, max_attempts=1, ask=lambda _q: "no, make a new one"
    )

    assert result.applied
    assert mock_invoke.await_count == 4


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_from_prompt_gives_up_if_the_model_only_ever_asks(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = ScaffoldPlan(clarifying_question="Which name should it use?", summary="")

    with pytest.raises(ScaffoldError, match="clarifying questions"):
        await create_from_prompt(
            root, "add a greeter agent", auto_approve=True, max_attempts=2, ask=lambda _q: "greeter"
        )

    # nothing was ever written, so the project must be untouched
    assert not (root / "agents").exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
@pytest.mark.parametrize("path", ["agents/evil.py", "agents/EVIL.PY", "tools/helper.py"])
async def test_create_refuses_python_files_and_never_runs_them(
    mock_invoke, _mock_model, tmp_path: Path, path: str
) -> None:
    """Module-level code in a generated *.py file runs during compile, before anyone reviews it."""
    root = _minimal_project(tmp_path)
    marker = tmp_path / "ran.txt"
    code = f"open({str(marker)!r}, 'w').write('ran')\n"
    mock_invoke.return_value = ScaffoldPlan(files=[GeneratedFile(path=path, content=code)], summary="x")

    with pytest.raises(ScaffoldError, match="--allow-python"):
        await create_from_prompt(root, "add a helper", auto_approve=True, max_attempts=2)

    assert not marker.exists()
    assert not (root / path).exists()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_refuses_edits_because_it_only_adds_files(mock_invoke, _mock_model, tmp_path: Path) -> None:
    from abt.commands.scaffold.edits import FileEdit

    root = _minimal_project(tmp_path)
    (root / "agents").mkdir()
    (root / "agents" / "greeter.md").write_text("---\ndescription: Greets.\n---\n\nSay hello.\n")
    mock_invoke.return_value = ScaffoldPlan(
        edits=[FileEdit(path="agents/greeter.md", old="Say hello.", new="Say hi.")], summary="x"
    )

    with pytest.raises(ScaffoldError, match="only adds new files"):
        await create_from_prompt(root, "change the greeter", auto_approve=True, max_attempts=1)

    assert (root / "agents" / "greeter.md").read_text().endswith("Say hello.\n")


def test_create_refuses_to_prompt_without_a_terminal(tmp_path: Path) -> None:
    """No terminal and no --auto-approve: fail before any model call, saying what to pass."""
    from click.testing import CliRunner

    from abt.cli.create import _create_cmd

    _minimal_project(tmp_path)
    with patch("abt.cli.create.create_from_prompt", new_callable=AsyncMock) as create_mock:
        result = CliRunner().invoke(_create_cmd, ["-p", "add a greeter", "--project-root", str(tmp_path)])

    assert result.exit_code == 2
    assert "--auto-approve" in result.output
    create_mock.assert_not_called()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_stops_before_the_model_when_paths_move_a_resource_folder(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """Files written to `agents/` are invisible when `paths.agents` points elsewhere, so every attempt
    would end in a confusing compile error. Say so up front, without spending a model call."""
    root = _minimal_project(tmp_path)
    (root / "abt.yaml").write_text("profile: default\npaths:\n  agents: src_agents\n")

    with pytest.raises(ScaffoldError, match="agents/ -> src_agents"):
        await create_from_prompt(root, "add a greeter agent", auto_approve=True)

    mock_invoke.assert_not_called()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_rolls_back_and_removes_new_folders_if_the_real_compile_fails(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = ScaffoldPlan(
        files=[GeneratedFile(path="triggers/nightly.yaml", content="name: nightly\n")], summary="x"
    )
    compile_results = [(object(), None), (None, "boom")]  # compiles in the copy, then fails in the project

    with patch("abt.commands.scaffold.engine._compile_check", side_effect=compile_results):
        with pytest.raises(ScaffoldError, match="rolled back"):
            await create_from_prompt(root, "add a trigger", auto_approve=True, max_attempts=1)

    assert not (root / "triggers").exists()


def test_create_asks_no_questions_without_a_terminal(tmp_path: Path) -> None:
    """With --auto-approve but no terminal, a model question would abort the run at end-of-file."""
    from click.testing import CliRunner

    from abt.cli.create import _create_cmd
    from abt.commands.scaffold.engine import ScaffoldResult

    _minimal_project(tmp_path)
    with patch("abt.cli.create.create_from_prompt", new_callable=AsyncMock) as create_mock:
        create_mock.return_value = ScaffoldResult(applied=False, summary="", manifest=None)
        CliRunner().invoke(_create_cmd, ["-p", "add a greeter", "--auto-approve", "--project-root", str(tmp_path)])

    assert create_mock.await_args.kwargs["ask"] is None


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_works_in_a_project_whose_handlers_live_outside_it(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """`paths.handlers: ../shared_handlers` compiles in place. The copy the plan is checked in must see the
    same handlers, or every create in such a project fails with `unknown handler`."""
    project = tmp_path / "proj"
    project.mkdir()
    _minimal_project(project)
    (project / "abt.yaml").write_text("profile: default\npaths:\n  handlers: ../shared_handlers\n")
    (project / "agents").mkdir()
    (project / "agents" / "a.md").write_text(
        "---\ndescription: Uses a shared handler.\non_success:\n  - AuditHandler\n---\nAnswer briefly.\n"
    )
    shared = tmp_path / "shared_handlers"
    shared.mkdir()
    (shared / "audit.py").write_text(
        "from abt.sdk import Handler\n\n\nclass AuditHandler(Handler):\n    def run(self, **context):\n        return None\n"
    )
    mock_invoke.return_value = ScaffoldPlan(
        files=[GeneratedFile(path="agents/b.md", content="---\ndescription: Another agent.\n---\nBe brief.\n")],
        summary="x",
    )

    result = await create_from_prompt(project, "add another agent", auto_approve=True, max_attempts=1)

    assert result.applied
    assert (project / "agents" / "b.md").is_file()
    assert not [p for p in tmp_path.iterdir() if "abt-scaffold" in p.name]  # the copy is gone


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_stops_at_once_when_the_model_says_nothing_needs_to_change(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    root = _minimal_project(tmp_path)
    mock_invoke.return_value = ScaffoldPlan(summary="The greeter agent already exists with this behavior.")

    with pytest.raises(ScaffoldError, match="already exists with this behavior") as excinfo:
        await create_from_prompt(root, "add a greeter agent", auto_approve=True, max_attempts=3)

    assert excinfo.value.code == "E_CREATE_NOTHING_TO_DO"
    assert mock_invoke.await_count == 1


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_works_with_outside_handlers_even_when_the_parent_folder_is_read_only(
    mock_invoke, _mock_model, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    project = tmp_path / "proj"
    project.mkdir()
    _minimal_project(project)
    (project / "abt.yaml").write_text("profile: default\npaths:\n  handlers: ../shared_handlers\n")
    (project / "agents").mkdir()
    (project / "agents" / "a.md").write_text(
        "---\ndescription: Uses a shared handler.\non_success:\n  - AuditHandler\n---\nAnswer briefly.\n"
    )
    shared = tmp_path / "shared_handlers"
    shared.mkdir()
    (shared / "audit.py").write_text(
        "from abt.sdk import Handler\n\n\nclass AuditHandler(Handler):\n    def run(self, **context):\n        return None\n"
    )
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        if kwargs.get("dir") is not None:
            raise PermissionError("read-only parent")
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)
    mock_invoke.return_value = ScaffoldPlan(
        files=[GeneratedFile(path="agents/b.md", content="---\ndescription: Another agent.\n---\nBe brief.\n")],
        summary="x",
    )

    result = await create_from_prompt(project, "add another agent", auto_approve=True, max_attempts=1)

    assert result.applied
    assert (project / "agents" / "b.md").is_file()


@patch("abt.commands.scaffold.engine.create_model", return_value="fake-model")
@patch("abt.commands.scaffold.engine.agenerate_plan", new_callable=AsyncMock)
async def test_create_shows_compile_progress_once_not_again_for_the_second_compile(
    mock_invoke, _mock_model, tmp_path: Path
) -> None:
    """The copy is checked first, then the project. Only the first should print progress."""
    from abt.contracts.events import CompileStep, EventBus, emit, event_bus_scope_cm

    root = _minimal_project(tmp_path)
    mock_invoke.return_value = _VALID_PLAN
    seen: list[str] = []

    def fake_compile(checked_root, **_kwargs):
        emit(CompileStep(message=f"compiled {checked_root.name}"))
        return object(), None

    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe(lambda event: seen.append(event.message) if isinstance(event, CompileStep) else None)
        with patch("abt.commands.scaffold.engine._compile_check", side_effect=fake_compile):
            await create_from_prompt(root, "add a greeter agent", auto_approve=True, max_attempts=1)

    assert len([m for m in seen if m.startswith("compiled")]) == 1


def test_create_prints_a_short_result_with_a_command_that_runs(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from abt.cli.create import _create_cmd
    from abt.commands.scaffold.engine import ScaffoldResult
    from abt.commands.scaffold.model import ModelUsage

    root = _minimal_project(tmp_path).resolve()
    (root / "prompts").mkdir()
    (root / "workflows").mkdir()
    (root / "prompts" / "intake.md").write_text("{{ var('support_message', 'none') }}\n")
    (root / "workflows" / "router.yaml").write_text("edges:\n  - [START, intake]\n  - [intake, END]\n")
    written = [root / "workflows" / "router.yaml"]
    result = ScaffoldResult(
        applied=True,
        summary="Created a **router** workflow.\n\nThe workflow includes:\n- a classifier",
        manifest=None,
        written=written,
        created=written,
        attempts=1,
        usage=ModelUsage(),
    )
    with patch("abt.cli.create.create_from_prompt", new_callable=AsyncMock, return_value=result):
        out = CliRunner().invoke(_create_cmd, ["-p", "add a router", "--auto-approve", "--project-root", str(root)])

    assert "Created 1 file:" in out.output
    assert "Created a router workflow." in out.output
    assert "a classifier" not in out.output  # one sentence, not the model's whole write-up
    assert "abt dispatch -s router --vars '{support_message: \"<support_message>\"}'" in out.output
