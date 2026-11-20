from __future__ import annotations

import os
from pathlib import Path

import pytest

from abt.checkpoint import CheckpointConfig
from abt.commands.chat.state import (
    ChatSession,
    pin_chat_sqlite_path,
    resolve_chat_sqlite_path,
    resolve_or_record_workflow_for_thread,
)
from abt.infra.config.settings import reset_settings


def test_chat_session_defaults_are_independent_per_instance() -> None:
    a = ChatSession(workflow="p", manifest=object(), thread_id="t", project_root=Path("."))
    b = ChatSession(workflow="p", manifest=object(), thread_id="t", project_root=Path("."))
    a.mocks["ticket"] = "x"
    assert b.mocks == {}
    assert a.live is not b.live


def test_first_use_of_thread_id_records_its_workflow(tmp_path: Path) -> None:
    db = tmp_path / "checkpoints.sqlite"
    resolve_or_record_workflow_for_thread(db, "tid-1", "support_ticket")
    resolve_or_record_workflow_for_thread(db, "tid-1", "support_ticket")  # same workflow: no-op


def test_thread_id_reused_with_different_workflow_is_refused(tmp_path: Path) -> None:
    db = tmp_path / "checkpoints.sqlite"
    resolve_or_record_workflow_for_thread(db, "tid-1", "support_ticket")
    with pytest.raises(ValueError, match="support_ticket.*chat_multi_source|chat_multi_source.*support_ticket"):
        resolve_or_record_workflow_for_thread(db, "tid-1", "chat_multi_source")


def test_compile_selector_for_uses_the_workflow_sigil_for_a_declared_workflow(tmp_path: Path) -> None:
    """A workflows/*.yaml name compiles under the explicit ``workflow:`` sigil, so
    ``abt chat <workflow>`` scopes MCP/credential validation to what the workflow references
    instead of compiling the whole project."""
    from abt.commands.chat.state import compile_selector_for

    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "support_ticket.yaml").write_text("trigger: manual\n", encoding="utf-8")

    assert compile_selector_for(tmp_path, "support_ticket") == "workflow:support_ticket"


def test_compile_selector_for_passes_through_a_non_workflow_name(tmp_path: Path) -> None:
    """An agent name (or a typo) stays a selector so the caller's own "not a workflow"
    check still raises a real error for it."""
    from abt.commands.chat.state import compile_selector_for

    (tmp_path / "workflows").mkdir()

    assert compile_selector_for(tmp_path, "triage") == "triage"


def test_resolve_chat_sqlite_path_defaults_to_project_root_target(tmp_path: Path) -> None:
    from abt.commands.chat.state import resolve_chat_sqlite_path

    path = resolve_chat_sqlite_path(project_root=tmp_path, workspace=None, checkpoint_config=None)

    assert path == (tmp_path / "target" / "checkpoint" / "checkpoints.sqlite").resolve()


def test_resolve_chat_sqlite_path_is_workspace_aware(tmp_path: Path) -> None:
    """SqliteBackend bases the default path on the WORKSPACE dir, not the project root, so
    the sidecar guard must too -- otherwise --workspace points the guard at a file the
    checkpoint backend never touches."""
    from abt.commands.chat.state import resolve_chat_sqlite_path

    ws = tmp_path / "ws"
    ws.mkdir()

    path = resolve_chat_sqlite_path(project_root=tmp_path, workspace=str(ws), checkpoint_config=None)

    assert path == (ws.resolve() / "target" / "checkpoint" / "checkpoints.sqlite")


def test_resolve_chat_sqlite_path_honours_abt_yaml_checkpoint_config_path(tmp_path: Path) -> None:
    """``checkpoint.config.path`` in abt.yaml overrides the default relative location; a
    relative value resolves against the workspace base, an absolute one wins outright."""
    from abt.commands.chat.state import resolve_chat_sqlite_path

    relative = resolve_chat_sqlite_path(
        project_root=tmp_path, workspace=None, checkpoint_config=CheckpointConfig(config={"path": "state/cp.sqlite"})
    )
    assert relative == (tmp_path / "state" / "cp.sqlite").resolve()

    absolute_target = tmp_path / "elsewhere" / "cp.sqlite"
    absolute = resolve_chat_sqlite_path(
        project_root=tmp_path, workspace=None, checkpoint_config=CheckpointConfig(config={"path": str(absolute_target)})
    )
    assert absolute == absolute_target


def test_pin_chat_sqlite_path_defaults_outside_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """target/ is wiped by clean_artifacts_before_cli, which silently destroyed chat history."""
    monkeypatch.delenv("ABT_CHECKPOINT_SQLITE_PATH", raising=False)
    reset_settings()
    try:
        path = pin_chat_sqlite_path(project_root=tmp_path, workspace=None, checkpoint_config=None)
        assert "target" not in path.parts
        assert path == (tmp_path / ".abt/chat/checkpoints.sqlite").resolve()
    finally:
        reset_settings()  # pin_chat_sqlite_path mutated the cache; don't let it leak to other tests


def test_pin_chat_sqlite_path_publishes_the_same_path_the_backend_will_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sidecar table lives INSIDE the checkpoint file, so both must resolve to one file.
    Publishing via ABT_CHECKPOINT_SQLITE_PATH makes that true by construction rather than by
    two copies of the same path logic agreeing."""
    monkeypatch.delenv("ABT_CHECKPOINT_SQLITE_PATH", raising=False)
    reset_settings()
    try:
        path = pin_chat_sqlite_path(project_root=tmp_path, workspace=None, checkpoint_config=None)
        assert os.environ["ABT_CHECKPOINT_SQLITE_PATH"] == str(path)
        assert resolve_chat_sqlite_path(project_root=tmp_path, workspace=None, checkpoint_config=None) == path
    finally:
        reset_settings()


def test_pin_chat_sqlite_path_respects_a_configured_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_CHECKPOINT_SQLITE_PATH", raising=False)
    reset_settings()
    try:
        cfg = CheckpointConfig(config={"path": "custom/cp.sqlite"})
        path = pin_chat_sqlite_path(project_root=tmp_path, workspace=None, checkpoint_config=cfg)
        assert path == (tmp_path / "custom/cp.sqlite").resolve()
        # The precedence check must actually run: without it, pin_chat_sqlite_path would
        # publish its own default and return THAT instead of the configured path.
        assert path != (tmp_path / ".abt/chat/checkpoints.sqlite").resolve()
        assert "ABT_CHECKPOINT_SQLITE_PATH" not in os.environ
    finally:
        reset_settings()


def test_pin_chat_sqlite_path_respects_the_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_CHECKPOINT_SQLITE_PATH", str(tmp_path / "mine.sqlite"))
    reset_settings()
    try:
        path = pin_chat_sqlite_path(project_root=tmp_path, workspace=None, checkpoint_config=None)
        assert path == (tmp_path / "mine.sqlite").resolve()
        # Must not have been overwritten with our own default.
        assert path != (tmp_path / ".abt/chat/checkpoints.sqlite").resolve()
    finally:
        reset_settings()
