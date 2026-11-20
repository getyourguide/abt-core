"""Unit tests for the ``abt chat`` CLI shim (startup validation, no REPL entry)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.cli import _cli
from abt.exceptions import AbtError
from abt.sources import SourceResource
from abt.workflows import WorkflowResource
from abt.workflows.schema import PlainEdge


def _agent(name: str) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="sys",
        compiled_prompts=["ping"],
        prompt_refs=["ping"],
    )


def _source(name: str) -> SourceResource:
    return SourceResource(
        unique_id=f"source.t.{name}",
        name=name,
        type="static_text",
        credentials_ns="c",
        source_path=f"sources/{name}.yaml",
    )


def _manifest_with_workflow(workflow_name: str, *, source_names: tuple[str, ...] = ()) -> WritableManifest:
    """A manifest containing exactly one workflow, named *workflow_name*.

    *source_names*, when given, are declared as source NODES feeding the workflow's one
    agent (``[source, agent]`` plain edges) -- needed to exercise anything that validates a
    pinned/mocked name against the session's real source universe (``known_source_names``),
    since the zero-arg default declares none.
    """
    wf = _agent(workflow_name)
    pm = {wf.name: []}
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={wf.name: wf},
        parent_map=pm,
        child_map=pm,
        skills=[],
        mcps=[],
        sources={name: _source(name) for name in source_names},
    )
    edges = (
        *(PlainEdge(source=name, target=wf.name) for name in source_names),
        PlainEdge(source="START", target=wf.name),
        PlainEdge(source=wf.name, target="END"),
    )
    m.workflows[workflow_name] = WorkflowResource(
        unique_id=f"workflow.t.{workflow_name}",
        name=workflow_name,
        edges=edges,
        source_path="workflows/flow.yaml",
    )
    return m


def test_chat_unknown_workflow_exits_nonzero_and_lists_available(tmp_path: Path) -> None:
    """``compile_manifest`` succeeds but returns a manifest that only knows about
    ``known_workflow`` — requesting ``nope`` must fail before any REPL entry, and the
    error message must list the known workflow names."""
    manifest = _manifest_with_workflow("known_workflow")
    runner = CliRunner()
    with patch("abt.cli.chat.compile_manifest", return_value=manifest):
        result = runner.invoke(_cli, ["chat", "nope", "--project-root", str(tmp_path)])
    assert result.exit_code != 0
    assert "known_workflow" in str(result.output) + str(result.exception)


def test_chat_startup_compile_failure_exits_nonzero_without_looping(tmp_path: Path) -> None:
    """A compile failure must raise before ``ChatSession``/``run_repl`` are ever reached —
    ``run_repl`` does not exist yet, so reaching it would be an ImportError, not
    just a nonzero exit. Patching ``abt.cli.chat.compile_manifest`` (the name bound in
    chat.py's own namespace via ``from ... import compile_manifest``) is required here:
    patching the original ``abt.artifacts.compile.compile_manifest`` attribute has no effect
    on the already-bound local name in ``abt.cli.chat``."""
    runner = CliRunner()
    with patch("abt.cli.chat.compile_manifest", side_effect=RuntimeError("boom")):
        result = runner.invoke(_cli, ["chat", "anything", "--project-root", str(tmp_path)])
    assert result.exit_code != 0
    assert "boom" in str(result.output) + str(result.exception)


def test_chat_real_workflow_name_compiles_with_workflow_sigil(tmp_path: Path) -> None:
    """Regression test for a real bug report: a genuine ``workflows/*.yaml``-declared
    workflow name is not an *agent* name, so it must never be passed through as a bare
    ``compile_selector`` (that always fails with "Unknown agent in selector"). ``chat.py``
    must detect it's a declared workflow first and compile it under the explicit
    ``workflow:`` sigil — which also scopes MCP validation to that workflow.

    ``run_repl`` is landed now, so this reaches the real REPL loop; ``CliRunner``
    supplies no stdin here, so ``input("> ")`` immediately raises ``EOFError`` and ``run_repl``
    returns 0 (its documented clean-exit path) rather than looping -- that's why
    ``result.exit_code == 0`` is a safe additional assertion below, not a fluke.
    """
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    mock_compile = MagicMock(return_value=manifest)
    runner = CliRunner()
    with patch("abt.cli.chat.compile_manifest", mock_compile):
        result = runner.invoke(_cli, ["chat", "support_ticket", "--project-root", str(tmp_path), "--ephemeral"])

    assert mock_compile.call_count == 1
    _, kwargs = mock_compile.call_args
    assert kwargs["compile_selector"] == "workflow:support_ticket", (
        "a declared workflow name must compile under the explicit `workflow:` sigil, "
        f"not be passed through as a bare agent selector; got {kwargs['compile_selector']!r}"
    )
    # Never fails with the two bug-report errors for a genuine workflow name.
    assert "E_CHAT_COMPILE" not in str(result.output)
    assert "E_UNKNOWN_WORKFLOW" not in str(result.output)
    assert result.exit_code == 0


def test_chat_activates_the_profile_before_compiling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real-world bug report: an ``{{ env_var('X') }}`` in an ``mcps/*.json`` config that
    only the active profile's ``env:`` block supplies failed compile with "environment
    variable 'X' is not set" even though X *was* in ``profiles.yaml`` -- ``abt chat`` called
    bare ``compile_manifest`` and never activated the profile (unlike ``abt dispatch``/``abt
    run``, which reach compile through ``bootstrap_project``, itself `apply_env()` +
    profile activation). This proves the fix: the profile's ``env:`` entry is in
    ``os.environ`` by the time ``compile_manifest`` is called, not after."""
    monkeypatch.delenv("CHAT_PROFILE_ACTIVATION_TEST_VAR", raising=False)
    (tmp_path / "abt.yaml").write_text("profile: t\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "t:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      model_id: fake:anything\n"
        "      env:\n"
        "        CHAT_PROFILE_ACTIVATION_TEST_VAR: from-profile\n",
        encoding="utf-8",
    )
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    seen_at_compile_time: dict[str, str | None] = {}

    def _fake_compile(*_args: object, **_kwargs: object) -> WritableManifest:
        seen_at_compile_time["value"] = os.environ.get("CHAT_PROFILE_ACTIVATION_TEST_VAR")
        return manifest

    runner = CliRunner()
    with patch("abt.cli.chat.compile_manifest", side_effect=_fake_compile):
        result = runner.invoke(_cli, ["chat", "support_ticket", "--project-root", str(tmp_path), "--ephemeral"])

    assert seen_at_compile_time.get("value") == "from-profile"
    assert result.exit_code == 0


def test_chat_no_thread_id_flag_generates_one_and_reaches_run_repl(tmp_path: Path) -> None:
    """Regression test: a plain ``abt chat WORKFLOW`` invocation with neither ``--thread-id``
    nor ``--ephemeral`` must NOT raise ``CheckpointConfigError`` — chat has no source-derived
    thread key (that's a dispatch-only concept), so it must mint its own short id rather than
    require one up front, matching the spec's transcript A/E (a generated id is printed and
    can be passed back via ``--thread-id`` to resume)."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    mock_run_repl = MagicMock(return_value=0)
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", mock_run_repl),
    ):
        result = runner.invoke(_cli, ["chat", "support_ticket", "--project-root", str(tmp_path)])

    assert "CheckpointConfigError" not in (str(result.output) + str(result.exception))
    assert mock_run_repl.call_count == 1
    (session,), _kwargs = mock_run_repl.call_args
    assert session.thread_id, "a thread_id must be generated when --thread-id is not given"
    assert result.exit_code == 0


def test_chat_ephemeral_passes_memory_backend_to_run_repl_and_session(tmp_path: Path) -> None:
    """--ephemeral must actually route to the memory checkpoint backend at runtime (not just
    skip the sqlite thread/workflow-mismatch guard): ChatSession.checkpoint_backend (what
    turn.py dispatches against) and run_repl's banner-driving `backend` kwarg must both be
    "memory", not "sqlite"."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    mock_run_repl = MagicMock(return_value=0)
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", mock_run_repl),
    ):
        result = runner.invoke(_cli, ["chat", "support_ticket", "--project-root", str(tmp_path), "--ephemeral"])

    assert result.exit_code == 0
    assert mock_run_repl.call_count == 1
    (session,), kwargs = mock_run_repl.call_args
    assert session.checkpoint_backend == "memory"
    assert kwargs.get("backend") == "memory"


def test_chat_checkpoint_backend_flag_reaches_both_session_and_repl_banner(tmp_path: Path) -> None:
    """Important review finding: --checkpoint-backend must not be silently ignored while the
    banner still claims to be using it. Both ChatSession.checkpoint_backend (read by turn.py
    for dispatch) and run_repl's `backend` kwarg (the banner) must reflect the flag's value --
    a single resolved_backend in chat.py feeds both, so they can never drift apart."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    mock_run_repl = MagicMock(return_value=0)
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", mock_run_repl),
    ):
        result = runner.invoke(
            _cli,
            [
                "chat",
                "support_ticket",
                "--project-root",
                str(tmp_path),
                "--checkpoint-backend",
                "bedrock_agentcore",
            ],
        )

    assert result.exit_code == 0
    assert mock_run_repl.call_count == 1
    (session,), kwargs = mock_run_repl.call_args
    assert session.checkpoint_backend == "bedrock_agentcore"
    assert kwargs.get("backend") == "bedrock_agentcore"


def test_chat_whitespace_only_thread_id_falls_back_to_generated_id(tmp_path: Path) -> None:
    """A whitespace-only --thread-id (e.g. shell-quoting mishap) must not collapse to an
    empty-string thread_id -- it must fall back to a generated id exactly like omitting the
    flag entirely."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    mock_run_repl = MagicMock(return_value=0)
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", mock_run_repl),
    ):
        result = runner.invoke(
            _cli,
            ["chat", "support_ticket", "--project-root", str(tmp_path), "--thread-id", "   "],
        )

    assert result.exit_code == 0
    (session,), _kwargs = mock_run_repl.call_args
    assert session.thread_id != "", "a whitespace-only --thread-id must not become an empty thread_id"
    assert session.thread_id.strip() == session.thread_id


def test_chat_workspace_flag_reaches_the_session(tmp_path: Path) -> None:
    """--workspace was accepted, documented as functional, and then silently dropped
    (turn.py hardcoded workspace=None). It must land on ChatSession, which is what turn.py
    reads when dispatching."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()

    manifest = _manifest_with_workflow("support_ticket")
    mock_run_repl = MagicMock(return_value=0)
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", mock_run_repl),
    ):
        result = runner.invoke(
            _cli,
            ["chat", "support_ticket", "--project-root", str(tmp_path), "--workspace", str(ws), "--ephemeral"],
        )

    assert result.exit_code == 0
    (session,), _kwargs = mock_run_repl.call_args
    assert session.workspace == str(ws)


def test_chat_workspace_flag_is_published_to_agent_workspace_dir_before_compiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ProjectContext.from_root()``
    resolves its own ``.workspace`` from ``AGENT_WORKSPACE_DIR`` (falling back to
    ``project_root`` when unset), and the ``apply_env()`` call right after it re-publishes
    that resolved value straight back into ``AGENT_WORKSPACE_DIR``. Setting the env var from
    ``--workspace`` only *after* (or never) would let ``apply_env()`` permanently pin the
    wrong (project-root) value for the rest of the process. ``--workspace`` must be published FIRST,
    exactly mirroring ``bootstrap_project``'s
    own order."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()

    manifest = _manifest_with_workflow("support_ticket")
    seen_at_compile_time: dict[str, str | None] = {}

    def _fake_compile(*_args: object, **_kwargs: object) -> WritableManifest:
        seen_at_compile_time["value"] = os.environ.get("AGENT_WORKSPACE_DIR")
        return manifest

    runner = CliRunner()
    with patch("abt.cli.chat.compile_manifest", side_effect=_fake_compile):
        result = runner.invoke(
            _cli,
            ["chat", "support_ticket", "--project-root", str(tmp_path), "--workspace", str(ws), "--ephemeral"],
        )

    assert result.exit_code == 0
    assert seen_at_compile_time.get("value") == str(ws.resolve())


def test_chat_sidecar_guard_is_skipped_for_a_non_sqlite_backend(tmp_path: Path) -> None:
    """The thread/workflow sidecar table lives inside the sqlite checkpoint file, so running
    the guard under `memory`/`bedrock_agentcore`/a plugin backend created and consulted a
    local sqlite file with nothing to do with where state actually lives."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    manifest = _manifest_with_workflow("support_ticket")
    mock_guard = MagicMock()
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", MagicMock(return_value=0)),
        patch("abt.commands.chat.state.resolve_or_record_workflow_for_thread", mock_guard),
    ):
        result = runner.invoke(
            _cli,
            [
                "chat",
                "support_ticket",
                "--project-root",
                str(tmp_path),
                "--checkpoint-backend",
                "bedrock_agentcore",
            ],
        )

    assert result.exit_code == 0
    mock_guard.assert_not_called()
    assert not (tmp_path / "target" / "checkpoint" / "checkpoints.sqlite").exists()


def test_chat_sidecar_guard_uses_the_workspace_aware_sqlite_path(tmp_path: Path) -> None:
    """The guard's sqlite path must be resolved the way SqliteBackend resolves it (base =
    --workspace when given, else the project root), not hardcoded to
    <project_root>/.abt/chat/checkpoints.sqlite -- and it must be workspace-aware, not
    project-root-aware, since --workspace changes where SqliteBackend itself writes."""
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()

    manifest = _manifest_with_workflow("support_ticket")
    mock_guard = MagicMock()
    runner = CliRunner()
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", MagicMock(return_value=0)),
        patch("abt.commands.chat.state.resolve_or_record_workflow_for_thread", mock_guard),
    ):
        result = runner.invoke(
            _cli,
            ["chat", "support_ticket", "--project-root", str(tmp_path), "--workspace", str(ws)],
        )

    assert result.exit_code == 0
    mock_guard.assert_called_once()
    sqlite_path = mock_guard.call_args.args[0]
    assert sqlite_path == (ws.resolve() / ".abt" / "chat" / "checkpoints.sqlite")


def test_mock_source_flag_pins_the_source_and_seeds_its_payload(tmp_path: Path) -> None:
    """--mock-source NAME=VALUE seeds ChatSession.mocks and marks the name pinned, so the
    typed-input router never targets it."""
    captured: dict = {}

    def _capture(session, *, backend):
        captured["session"] = session
        return 0

    runner = CliRunner()
    with (
        patch(
            "abt.cli.chat.compile_manifest",
            return_value=_manifest_with_workflow("p", source_names=("ticket",)),
        ),
        patch("abt.commands.chat.session.run_repl", side_effect=_capture),
    ):
        result = runner.invoke(
            _cli,
            [
                "chat",
                "p",
                "--project-root",
                str(tmp_path),
                "--ephemeral",
                "--mock-source",
                "ticket=PROJ-1",
            ],
        )

    assert result.exit_code == 0, result.output + str(result.exception)
    session = captured["session"]
    assert session.mocks == {"ticket": "PROJ-1"}
    assert session.pinned == frozenset({"ticket"})


def test_mock_sources_blob_also_pins(tmp_path: Path) -> None:
    """--mock-sources '<yaml>' must pin identically to --mock-source; both flow through
    merge_cli_mock_sources, so neither may be the only one that pins."""
    captured: dict = {}

    def _capture(session, *, backend):
        captured["session"] = session
        return 0

    runner = CliRunner()
    with (
        patch(
            "abt.cli.chat.compile_manifest",
            return_value=_manifest_with_workflow("p", source_names=("ticket", "alert")),
        ),
        patch("abt.commands.chat.session.run_repl", side_effect=_capture),
    ):
        result = runner.invoke(
            _cli,
            [
                "chat",
                "p",
                "--project-root",
                str(tmp_path),
                "--ephemeral",
                "--mock-sources",
                '{ticket: "PROJ-1", alert: "p2"}',
            ],
        )

    assert result.exit_code == 0, result.output + str(result.exception)
    assert captured["session"].pinned == frozenset({"ticket", "alert"})


def test_mock_source_unknown_name_exits_nonzero_before_repl(tmp_path: Path) -> None:
    """A typo'd --mock-source name (Finding 1) must be a hard startup error, exactly like
    `abt dispatch`/`abt run`'s ``validate_mock_sources_for_agent`` -- not silently ignored
    and left to surface later as a confusing "name the source" message on the user's first
    typed line. run_repl must never be reached: patching it with a side effect that fails
    the test if called is what proves this, not just checking the exit code."""
    runner = CliRunner()
    with (
        patch(
            "abt.cli.chat.compile_manifest",
            return_value=_manifest_with_workflow("p", source_names=("ticket", "alert")),
        ),
        patch("abt.commands.chat.session.run_repl", side_effect=AssertionError("run_repl must not run")),
    ):
        result = runner.invoke(
            _cli,
            [
                "chat",
                "p",
                "--project-root",
                str(tmp_path),
                "--ephemeral",
                "--mock-source",
                "tickte=PROJ-1",
            ],
        )

    combined = str(result.output) + str(result.exception)
    assert result.exit_code != 0, combined
    assert "tickte" in combined
    assert "ticket" in combined
    assert "alert" in combined


def test_malformed_mock_source_pair_is_reported_as_cli_usage(tmp_path: Path) -> None:
    """A ``--mock-source`` pair with no ``=`` makes ``merge_cli_mock_sources`` raise
    ``click.BadParameter``. chat must surface that as ``E_CLI_USAGE`` like ``abt run``/
    ``abt dispatch`` (cli/run.py wraps the identical call), not fall through to Click's
    generic parameter error. run_repl must never be reached."""
    runner = CliRunner()
    with (
        patch(
            "abt.cli.chat.compile_manifest",
            return_value=_manifest_with_workflow("p", source_names=("ticket",)),
        ),
        patch("abt.commands.chat.session.run_repl", side_effect=AssertionError("run_repl must not run")),
    ):
        result = runner.invoke(
            _cli,
            ["chat", "p", "--project-root", str(tmp_path), "--ephemeral", "--mock-source", "no-equals-sign"],
        )

    combined = str(result.output) + str(result.exception)
    assert result.exit_code != 0, combined
    # Assert the ERROR TYPE, not just the text: an unwrapped click.BadParameter also exits
    # non-zero and also names the bad pair, so a message-only assertion would pass with or
    # without the wrapping and prove nothing.
    assert isinstance(result.exception, AbtError), f"expected AbtError, got {result.exception!r}"
    assert result.exception.code == "E_CLI_USAGE", result.exception.code
    assert "no-equals-sign" in combined, combined


def test_mock_source_known_name_still_reaches_repl(tmp_path: Path) -> None:
    """Regression guard for the fix above: a --mock-source name that IS declared on the
    workflow's agent must still pass validation and reach run_repl (the exact case the
    unknown-name test above must not break)."""
    captured: dict = {}

    def _capture(session, *, backend):
        captured["session"] = session
        return 0

    runner = CliRunner()
    with (
        patch(
            "abt.cli.chat.compile_manifest",
            return_value=_manifest_with_workflow("p", source_names=("ticket", "alert")),
        ),
        patch("abt.commands.chat.session.run_repl", side_effect=_capture),
    ):
        result = runner.invoke(
            _cli,
            [
                "chat",
                "p",
                "--project-root",
                str(tmp_path),
                "--ephemeral",
                "--mock-source",
                "ticket=PROJ-1",
            ],
        )

    assert result.exit_code == 0, result.output + str(result.exception)
    assert captured["session"].pinned == frozenset({"ticket"})


def _chat_backend_for(tmp_path: Path, manifest: WritableManifest, *extra_args: str) -> str:
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir(exist_ok=True)
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")
    mock_run_repl = MagicMock(return_value=0)
    with (
        patch("abt.cli.chat.compile_manifest", return_value=manifest),
        patch("abt.commands.chat.session.run_repl", mock_run_repl),
    ):
        result = CliRunner().invoke(_cli, ["chat", "support_ticket", "--project-root", str(tmp_path), *extra_args])
    assert result.exit_code == 0, result.output
    (session,), kwargs = mock_run_repl.call_args
    assert session.checkpoint_backend == kwargs["backend"]
    return session.checkpoint_backend


def test_chat_env_checkpoint_backend_overrides_sqlite_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ABT_CHECKPOINT_BACKEND outranks chat's sqlite default, like it does for run/dispatch."""
    from abt.infra.config.settings import reset_settings

    monkeypatch.setenv("ABT_CHECKPOINT_BACKEND", "memory")
    reset_settings()
    try:
        assert _chat_backend_for(tmp_path, _manifest_with_workflow("support_ticket")) == "memory"
    finally:
        monkeypatch.delenv("ABT_CHECKPOINT_BACKEND")
        reset_settings()


def test_chat_project_config_checkpoint_backend_overrides_sqlite_default(tmp_path: Path) -> None:
    from abt.checkpoint.spec import CheckpointConfig

    manifest = _manifest_with_workflow("support_ticket")
    manifest.project_config = manifest.project_config.model_copy(
        update={"checkpoint": CheckpointConfig(backend="memory")}
    )
    assert _chat_backend_for(tmp_path, manifest) == "memory"


def test_chat_cli_flag_still_beats_project_config_checkpoint_backend(tmp_path: Path) -> None:
    from abt.checkpoint.spec import CheckpointConfig

    manifest = _manifest_with_workflow("support_ticket")
    manifest.project_config = manifest.project_config.model_copy(
        update={"checkpoint": CheckpointConfig(backend="memory")}
    )
    assert _chat_backend_for(tmp_path, manifest, "--checkpoint-backend", "bedrock_agentcore") == "bedrock_agentcore"


def test_chat_defaults_to_sqlite_when_nothing_configures_a_backend(tmp_path: Path) -> None:
    assert _chat_backend_for(tmp_path, _manifest_with_workflow("support_ticket")) == "sqlite"
