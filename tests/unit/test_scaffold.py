"""Unit tests for :mod:`abt.commands.scaffold`, the engine behind ``abt create`` / ``abt modify``."""

from __future__ import annotations

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from abt.artifacts import compile_manifest
from abt.commands.scaffold.engine import find_unresolved_source_type
from abt.commands.scaffold.model import agenerate_plan
from abt.commands.scaffold.spec import RESOURCE_DIRS, format_project_spec
from abt.commands.scaffold.tools import make_scaffold_tools


def _write_profiles(root: Path) -> None:
    (root / "profiles.yaml").write_text(
        "default:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: bedrock_converse:eu.anthropic.claude-haiku-4-5-20251001-v1:0\n"
        "      region: eu-central-1\n"
    )


def test_format_project_spec_lists_source_types_without_local(tmp_path: Path) -> None:
    spec = format_project_spec(tmp_path)
    assert "local" not in spec.split("sources/<name>.yaml `type:` values")[1].split("\n")[0]


def test_format_project_spec_lists_exposure_types_with_local(tmp_path: Path) -> None:
    spec = format_project_spec(tmp_path)
    assert "local" in spec.split("exposures/<name>.yaml `type:` values")[1].split("\n")[0]


def test_format_project_spec_includes_project_local_provider_types(tmp_path: Path) -> None:
    """Regression: a project's own providers/*.py registrations must appear in the
    generated type list, not just built-in/entry-point types."""
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "custom.py").write_text(
        "\n".join(
            [
                "from abt.sources.registry import source_provider",
                "",
                "@source_provider('my_custom_source')",
                "def provide(*, credentials, config):",
                "    return 'x'",
            ]
        ),
        encoding="utf-8",
    )

    spec = format_project_spec(tmp_path)

    assert "my_custom_source" in spec.split("sources/<name>.yaml `type:` values")[1].split("\n")[0]


def test_format_project_spec_preserves_jinja_double_braces(tmp_path: Path) -> None:
    """Regression: the type lists must be spliced in without running the whole spec
    through str.format — that would collapse every ``{{ var(...) }}`` example to ``{ }``."""
    spec = format_project_spec(tmp_path)
    assert "{{ var('channel_id', 'C0EXAMPLE01') }}" in spec
    assert "{ var('channel_id', 'C0EXAMPLE01') }" not in spec.replace("{{ var('channel_id', 'C0EXAMPLE01') }}", "")


def test_find_unresolved_source_type_flags_unregistered_type(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    _write_profiles(tmp_path)
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "greeter.md").write_text("---\ndescription: Greets people.\n---\n\nSay hello.\n")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "greet_task.md").write_text("Greet the user.\n")
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "bogus.yaml").write_text("name: bogus\ntype: local\n", encoding="utf-8")

    manifest = compile_manifest(tmp_path)
    unresolved = find_unresolved_source_type(manifest, project_root=tmp_path)

    assert unresolved is not None
    assert unresolved.name == "bogus"
    assert unresolved.type == "local"


def test_find_unresolved_source_type_returns_none_when_all_resolve(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    _write_profiles(tmp_path)
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "greeter.md").write_text("---\ndescription: Greets people.\n---\n\nSay hello.\n")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "greet_task.md").write_text("Greet the user.\n")
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "thread.yaml").write_text(
        "name: thread\ntype: slack_thread\ncredentials: slack\nconfig:\n"
        "  channel_id: \"{{ var('channel_id', 'C123') }}\"\n  thread_ts: \"{{ var('thread_ts', '') }}\"\n",
        encoding="utf-8",
    )

    manifest = compile_manifest(tmp_path)
    assert find_unresolved_source_type(manifest, project_root=tmp_path) is None


def _tool(tools, name: str):
    return next(t for t in tools if t.name == name)


def test_list_docs_lists_markdown_files_under_docs_dir(tmp_path: Path, monkeypatch) -> None:
    docs_dir = tmp_path / "docs"
    (docs_dir / "guides").mkdir(parents=True)
    (docs_dir / "guides" / "watch.md").write_text("# Watch\n")
    (docs_dir / "index.md").write_text("# Index\n")
    monkeypatch.setattr("abt.commands.scaffold.tools._framework_docs_dir", lambda: docs_dir)

    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "list_docs").invoke({})

    assert "index.md" in result
    assert "guides/watch.md" in result


def test_list_docs_degrades_when_no_docs_dir_present(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("abt.commands.scaffold.tools._framework_docs_dir", lambda: None)

    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "list_docs").invoke({})

    assert "no framework docs available" in result


def test_read_doc_returns_full_content(tmp_path: Path, monkeypatch) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "index.md").write_text("# Hello docs\n")
    monkeypatch.setattr("abt.commands.scaffold.tools._framework_docs_dir", lambda: docs_dir)

    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "read_doc").invoke({"path": "index.md"})

    assert "Hello docs" in result


def test_read_doc_refuses_path_escaping_docs_dir(tmp_path: Path, monkeypatch) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    monkeypatch.setattr("abt.commands.scaffold.tools._framework_docs_dir", lambda: docs_dir)

    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "read_doc").invoke({"path": "../../../etc/passwd"})

    assert "No such doc" in result


def test_read_project_file_returns_existing_file_content(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "greeter.md").write_text("---\ndescription: Greets.\n---\n\nHi there.\n")

    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "read_project_file").invoke({"path": "agents/greeter.md"})

    assert "Hi there." in result


def test_read_project_file_refuses_path_outside_allowed_dirs(tmp_path: Path) -> None:
    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "read_project_file").invoke({"path": "../outside.md"})

    assert "Refusing" in result


def test_read_project_file_reports_missing_file(tmp_path: Path) -> None:
    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    result = _tool(tools, "read_project_file").invoke({"path": "agents/does-not-exist.md"})

    assert "No such file" in result


def test_read_project_file_records_the_path_it_showed(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "greeter.md").write_text("---\ndescription: Greets.\n---\n\nHi there.\n")

    tools, read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    _tool(tools, "read_project_file").invoke({"path": "agents/greeter.md"})

    assert read_files == {"agents/greeter.md"}


def test_read_project_file_does_not_record_a_failed_read(tmp_path: Path) -> None:
    tools, read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    _tool(tools, "read_project_file").invoke({"path": "agents/does-not-exist.md"})

    assert read_files == set()


class _DummyPlan(BaseModel):
    note: str = ""


class _FakeToolCallingModel:
    """Always calls a tool, never stopping on its own -- proves the exploration loop's round cap
    bounds it instead of relying on the model to behave."""

    def __init__(self, tool_call_message: AIMessage, final_plan: _DummyPlan) -> None:
        self._tool_call_message = tool_call_message
        self._final_plan = final_plan
        self._structured = False
        self.tool_round_calls = 0

    def bind_tools(self, _tools):
        return self

    def with_structured_output(self, _schema, **_kwargs):
        self._structured = True
        return self

    async def ainvoke(self, _messages):
        if self._structured:
            return {"parsed": self._final_plan, "raw": None, "parsing_error": None}
        self.tool_round_calls += 1
        return self._tool_call_message


async def test_agenerate_plan_stops_at_the_exploration_round_cap(tmp_path: Path) -> None:
    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    tool_call_message = AIMessage(content="", tool_calls=[{"name": "list_docs", "args": {}, "id": "call_1"}])
    final_plan = _DummyPlan(note="done")
    model = _FakeToolCallingModel(tool_call_message, final_plan)

    result = await agenerate_plan(model, [], _DummyPlan, tools, timeout_seconds=5, max_exploration_rounds=3)

    assert result is final_plan
    assert model.tool_round_calls == 3


async def test_agenerate_plan_stops_early_once_the_model_stops_calling_tools(tmp_path: Path) -> None:
    tools, _read_files = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    final_plan = _DummyPlan(note="done")

    class _OneRoundModel(_FakeToolCallingModel):
        async def ainvoke(self, messages):
            if self._structured:
                return {"parsed": self._final_plan, "raw": None, "parsing_error": None}
            self.tool_round_calls += 1
            return AIMessage(content="", tool_calls=[])

    model = _OneRoundModel(AIMessage(content=""), final_plan)

    result = await agenerate_plan(model, [], _DummyPlan, tools, timeout_seconds=5, max_exploration_rounds=6)

    assert result is final_plan
    assert model.tool_round_calls == 1


async def test_agenerate_plan_never_sends_a_blank_tool_result(tmp_path: Path) -> None:
    """The loop calls the model outside the agent middleware stack. A read-only tool with nothing
    to report returns "" — some providers reject that, so neither the next exploration round nor
    the final structured call may carry it."""
    from langchain_core.messages import ToolMessage
    from langchain_core.tools import tool

    @tool
    def nothing_found() -> str:
        """Search that matches nothing."""
        return ""

    sent: list[list] = []

    class _RecordingModel(_FakeToolCallingModel):
        async def ainvoke(self, messages):
            sent.append(list(messages))
            return await super().ainvoke(messages)

    call = AIMessage(content="", tool_calls=[{"name": "nothing_found", "args": {}, "id": "call_1"}])
    model = _RecordingModel(call, _DummyPlan(note="done"))

    await agenerate_plan(model, [], _DummyPlan, [nothing_found], timeout_seconds=5, max_exploration_rounds=2)

    tool_results = [m for messages in sent for m in messages if isinstance(m, ToolMessage)]
    assert len(sent) == 3  # two exploration rounds + the structured call
    assert tool_results, "the empty tool result should have reached the model"
    assert all(m.content for m in tool_results)


def test_read_project_file_pages_through_a_long_file(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "long.md").write_text("".join(f"line {i}\n" for i in range(1, 901)))
    tools, read_paths = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    read_project_file = _tool(tools, "read_project_file")

    first = read_project_file.invoke({"path": "prompts/long.md", "offset": 1, "limit": 400})
    second = read_project_file.invoke({"path": "prompts/long.md", "offset": 401, "limit": 400})

    assert "line 400\n" in first and "line 401\n" not in first
    assert "offset=401 to continue" in first
    assert "line 401\n" in second and "line 800\n" in second
    assert read_paths == {"prompts/long.md"}


def test_spec_teaches_only_agent_frontmatter_keys_the_compiler_accepts(tmp_path: Path) -> None:
    """The model copies the spec's examples. A key the compiler ignores (``prompts:`` on an agent) makes
    every generated agent quietly lose its prompt wiring."""
    import re

    from abt.artifacts.discovery import _NODE_KEYS

    spec = format_project_spec(tmp_path)
    after_heading = spec[spec.index("## agents/<name>.md") :].split("\n", 1)[1]
    frontmatter = after_heading.split("---\n", 2)[1]
    keys = set(re.findall(r"^([a-z_]+):", frontmatter, re.MULTILINE))

    assert keys
    assert keys <= set(_NODE_KEYS)


class _UsageModel:
    """Exploration answers once with no tool calls; the structured call reports its own usage."""

    def __init__(self) -> None:
        self._structured = False

    def bind_tools(self, _tools):
        return self

    def with_structured_output(self, _schema, **_kwargs):
        self._structured = True
        return self

    async def ainvoke(self, _messages):
        if self._structured:
            raw = AIMessage(content="", usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7})
            return {"parsed": _DummyPlan(note="done"), "raw": raw, "parsing_error": None}
        return AIMessage(content="", usage_metadata={"input_tokens": 7, "output_tokens": 3, "total_tokens": 10})


async def test_agenerate_plan_counts_every_model_call_into_usage(tmp_path: Path) -> None:
    from abt.commands.scaffold.model import ModelUsage

    tools, _read_paths = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    usage = ModelUsage()

    await agenerate_plan(_UsageModel(), [], _DummyPlan, tools, timeout_seconds=5, usage=usage)

    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (2, 12, 5)


async def test_agenerate_plan_spends_one_time_budget_across_its_model_calls(tmp_path: Path) -> None:
    """Each model call takes 0.3 s. With a 1 s budget for the attempt, the loop must stop early instead of
    running every round at the full per-call timeout."""
    import asyncio

    tools, _read_paths = make_scaffold_tools(tmp_path, RESOURCE_DIRS)

    class _SlowLoopingModel:
        def bind_tools(self, _tools):
            return self

        def with_structured_output(self, _schema, **_kwargs):
            return self

        async def ainvoke(self, _messages):
            await asyncio.sleep(0.3)
            return AIMessage(content="", tool_calls=[{"name": "list_docs", "args": {}, "id": "call-1"}])

    with pytest.raises(TimeoutError):
        await agenerate_plan(_SlowLoopingModel(), [], _DummyPlan, tools, timeout_seconds=1.0, max_exploration_rounds=6)


def test_compile_check_is_live_when_the_project_asks_for_it(tmp_path: Path) -> None:
    from unittest.mock import patch

    from abt.commands.scaffold import engine as sc

    with (
        patch("abt.commands.flags.effective_live_compile", return_value=True),
        patch("abt.commands.compile.compile_project", side_effect=RuntimeError("stop")) as compile_mock,
    ):
        manifest, error = sc._compile_check(
            tmp_path, target=None, profiles_dir=None, profile=None, publish_profile_env=False
        )

    assert (manifest, error) == (None, "stop")
    assert compile_mock.call_args.kwargs["live"] is True


def test_read_project_file_reports_empty_and_out_of_range_reads(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "empty.md").write_text("")
    (tmp_path / "prompts" / "short.md").write_text("one\ntwo\n")
    tools, read_paths = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    read_project_file = _tool(tools, "read_project_file")

    assert read_project_file.invoke({"path": "prompts/empty.md"}) == "(empty file)"
    assert "past the end" in read_project_file.invoke({"path": "prompts/short.md", "offset": 9})
    assert read_project_file.invoke({"path": "prompts/short.md", "offset": 0}) == "offset and limit must be at least 1"
    assert read_paths == {"prompts/empty.md"}  # a read that showed nothing doesn't license an edit


def test_read_project_file_shows_the_start_of_a_line_longer_than_the_cap(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "minified.md").write_text("x" * 20_000 + "\ntail\n")
    tools, _read_paths = make_scaffold_tools(tmp_path, RESOURCE_DIRS)

    shown = _tool(tools, "read_project_file").invoke({"path": "prompts/minified.md"})

    assert shown.startswith("x" * 100)
    assert "offset=2 to continue" in shown
    assert "tail" not in shown


def test_progress_says_what_is_happening_and_only_a_retry_mentions_attempts() -> None:
    from abt.commands.scaffold.engine import _progress_message
    from abt.commands.scaffold.spec import CREATE, MODIFY

    assert _progress_message(CREATE.generating, 1, 3) == "Designing the files…"
    assert _progress_message(MODIFY.generating, 1, 3) == "Working out the changes…"
    assert _progress_message(MODIFY.generating, 2, 3) == "Working out the changes again (attempt 2 of 3)…"


def test_the_plan_asks_the_model_for_a_one_sentence_summary() -> None:
    from abt.commands.scaffold.plan import ScaffoldPlan

    assert "One short sentence" in (ScaffoldPlan.model_fields["summary"].description or "")


def test_change_summary_counts_files_with_the_right_plural(tmp_path: Path) -> None:
    from abt.commands.scaffold.plan import format_change_summary
    from abt.commands.scaffold.stage import PlannedChange

    root = tmp_path.resolve()
    one = PlannedChange(target=root / "agents" / "a.md", original=None, new="x\n")
    two = PlannedChange(target=root / "agents" / "b.md", original=b"old\n", new="new\n")

    assert format_change_summary([one], root).startswith("1 file will change (1 new, 0 edited, +1 -0 lines)")
    assert format_change_summary([one, two], root).startswith("2 files will change (1 new, 1 edited, +2 -1 lines)")


def test_list_existing_resources_includes_nested_files(tmp_path: Path) -> None:
    from abt.commands.scaffold.tools import list_existing_resources

    (tmp_path / "workflows" / "platform").mkdir(parents=True)
    (tmp_path / "workflows" / "top.yaml").write_text("name: top\n")
    (tmp_path / "workflows" / "platform" / "data_platform.yaml").write_text("name: data_platform\n")

    assert list_existing_resources(tmp_path, ("workflows",)) == "- workflows/: platform/data_platform.yaml, top.yaml"


def _touch(root: Path, *rels: str) -> None:
    for rel in rels:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")


def test_list_existing_resources_recurses_several_levels_and_dirs(tmp_path: Path) -> None:
    from abt.commands.scaffold.tools import list_existing_resources

    _touch(tmp_path, "agents/a/b/deep.md", "agents/top.md", "workflows/team/x.yaml")

    assert list_existing_resources(tmp_path, ("agents", "workflows")) == (
        "- agents/: a/b/deep.md, top.md\n- workflows/: team/x.yaml"
    )


def test_list_existing_resources_keeps_same_stem_files_apart(tmp_path: Path) -> None:
    from abt.commands.scaffold.tools import list_existing_resources

    _touch(tmp_path, "agents/one/helper.md", "agents/two/helper.md")

    assert list_existing_resources(tmp_path, ("agents",)) == "- agents/: one/helper.md, two/helper.md"


def test_list_existing_resources_skips_hidden_and_pycache(tmp_path: Path) -> None:
    from abt.commands.scaffold.tools import list_existing_resources

    _touch(tmp_path, "tools/t.py", "tools/__pycache__/t.cpython-313.pyc", "tools/.DS_Store", "tools/.hidden/h.py")

    assert list_existing_resources(tmp_path, ("tools",)) == "- tools/: t.py"


def test_list_existing_resources_honours_abtignore(tmp_path: Path) -> None:
    from abt.commands.scaffold.tools import list_existing_resources

    _touch(tmp_path, "agents/keep.md", "agents/drafts/skip.md")
    (tmp_path / ".abtignore").write_text("agents/drafts/*\n")

    assert list_existing_resources(tmp_path, ("agents",)) == "- agents/: keep.md"


def test_list_existing_resources_empty_or_missing_dirs(tmp_path: Path) -> None:
    from abt.commands.scaffold.tools import list_existing_resources

    (tmp_path / "agents" / "empty").mkdir(parents=True)

    assert list_existing_resources(tmp_path, ("agents", "workflows")) == "(empty project)"


def test_every_listed_path_can_be_read_back(tmp_path: Path) -> None:
    """The listing is the model's only map: each entry must be a path `read_project_file` accepts."""
    from abt.commands.scaffold.tools import list_existing_resources

    _touch(tmp_path, "workflows/platform/data_platform.yaml")
    listing = list_existing_resources(tmp_path, ("workflows",))
    listed = listing.removeprefix("- workflows/: ")
    tools, read_paths = make_scaffold_tools(tmp_path, RESOURCE_DIRS)
    read_project_file = next(t for t in tools if t.name == "read_project_file")

    assert read_project_file.invoke({"path": f"workflows/{listed}"}) == "x\n"
    assert read_paths == {"workflows/platform/data_platform.yaml"}
