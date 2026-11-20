"""End-to-end tests for the ``abt approvals`` CLI subcommands.

Each subcommand (``list``, ``show``, ``poll``, ``resume``, ``cancel``) is
exercised against a real :class:`SqliteApprovalStore` so the formatting,
exit codes, and store-side mutations are all observed.  The Slack/Jira
adapter network calls are short-circuited by patching
``resolve_approval_resource_by_name`` so the tests stay hermetic.

Coverage focus: ``src/abt/cli/approvals.py`` was at 23% before this file
because the subcommands had no end-to-end tests.  Each Click command is
invoked through :class:`click.testing.CliRunner` so the option parsing,
filter logic, formatting, and error paths are all exercised.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from abt.cli.approvals import _approvals_cmd
from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalPollResult,
    ApprovalStatus,
    AuthorizedApprovers,
)
from abt.infra.approvals.store import SqliteApprovalStore

pytestmark = pytest.mark.usefixtures("abt_project_dirs")

# ---------------------------------------------------------------------------
# Fixtures — build a real on-disk store so the CLI sees authentic rows.
# ---------------------------------------------------------------------------


def _row(
    *,
    approval_id: str,
    thread_id: str = "thr_main",
    workflow_name: str = "wf_x",
    tool_name: str = "delete_records",
    resource_name: str = "slack_hitl",
    status: ApprovalStatus = ApprovalStatus.pending,
    handle: dict | None = None,
) -> Approval:
    return Approval(
        approval_id=approval_id,
        thread_id=thread_id,
        workflow_name=workflow_name,
        tool_name=tool_name,
        tool_args_hash="hash",
        resource_name=resource_name,
        resource_type="slack",
        status=status,
        handle=handle,
        config_nonsecret_json='{"k":"v"}',
        config_hash="abc" * 21 + "x",  # 64-char-ish, doesn't matter for tests
        prompt_index=0,
        created_at=datetime(2026, 4, 21, 12, 0, 0, tzinfo=UTC),
    )


@pytest.fixture
def project_root_with_store(tmp_path: Path) -> Path:
    """A tmp project root containing a ``target/approvals/approvals.sqlite``.

    The CLI calls ``get_approval_store(root)`` which lays down its DB at
    ``<root>/target/approvals/approvals.sqlite`` — by pre-creating the
    store at that path we can seed rows that the CLI will then read.
    """
    store_dir = tmp_path / "target" / "approvals"
    store_dir.mkdir(parents=True)
    # Touch the file so the path exists; the CLI will open it lazily.
    return tmp_path


@pytest.fixture
def seeded_store(project_root_with_store: Path):
    """Open the SQLite store at the canonical CLI location and seed rows."""
    store = SqliteApprovalStore(project_root_with_store / "target" / "approvals" / "approvals.sqlite")
    yield store
    store.close()


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


# ---------------------------------------------------------------------------
# `abt approvals list`
# ---------------------------------------------------------------------------


class TestListCommand:
    def test_empty_store_prints_no_approvals(self, runner: CliRunner, project_root_with_store: Path) -> None:
        result = runner.invoke(
            _approvals_cmd,
            ["list", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 0
        assert "No approvals found." in result.output

    def test_lists_pending_row_with_header_and_data(
        self, runner: CliRunner, project_root_with_store: Path, seeded_store
    ) -> None:
        seeded_store.create(_row(approval_id="ap_1"))
        result = runner.invoke(
            _approvals_cmd,
            ["list", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 0, result.output
        # Fixed-width format with column headers.
        for col in ("ID", "STATUS", "AGENT", "TOOL", "RESOURCE", "CREATED"):
            assert col in result.output
        # Row content.
        assert "ap_1" in result.output
        assert "pending" in result.output
        assert "wf_x" in result.output
        assert "delete_records" in result.output

    def test_filter_by_thread_id_drops_other_threads(
        self, runner: CliRunner, project_root_with_store: Path, seeded_store
    ) -> None:
        seeded_store.create(_row(approval_id="ap_1", thread_id="thr_a"))
        seeded_store.create(_row(approval_id="ap_2", thread_id="thr_b"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "list",
                "--thread-id",
                "thr_a",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert "ap_1" in result.output
        assert "ap_2" not in result.output

    def test_filter_by_thread_id_is_not_limited_to_the_newest_rows_overall(
        self, runner: CliRunner, project_root_with_store: Path, seeded_store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The thread filter is a keyed lookup, so older rows of that thread are listed even when newer rows of other threads fill the cap."""
        monkeypatch.setattr("abt.commands.approvals._LIST_LIMIT", 3)
        for i in range(3):
            seeded_store.create(
                _row(approval_id=f"old_{i}", thread_id="thr_a").model_copy(
                    update={"created_at": datetime(2026, 1, 1 + i, tzinfo=UTC)}
                )
            )
            seeded_store.create(
                _row(approval_id=f"new_{i}", thread_id="thr_b").model_copy(
                    update={"created_at": datetime(2026, 3, 1 + i, tzinfo=UTC)}
                )
            )
        result = runner.invoke(
            _approvals_cmd, ["list", "--thread-id", "thr_a", "--project-root", str(project_root_with_store)]
        )
        ids = [line.split()[0] for line in result.output.splitlines() if line.startswith(("old_", "new_"))]
        assert ids == ["old_2", "old_1", "old_0"]

    def test_filter_by_agent(self, runner: CliRunner, project_root_with_store: Path, seeded_store) -> None:
        seeded_store.create(_row(approval_id="ap_a", workflow_name="wf_a"))
        seeded_store.create(_row(approval_id="ap_b", workflow_name="wf_b"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "list",
                "--agent",
                "wf_b",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert "ap_a" not in result.output
        assert "ap_b" in result.output

    def test_filter_by_status_failed_includes_failed_rows(
        self, runner: CliRunner, project_root_with_store: Path, seeded_store
    ) -> None:
        """Regression: ``failed`` was missing from the help text and the
        filter must accept it."""
        seeded_store.create(_row(approval_id="ap_p"))
        seeded_store.create(_row(approval_id="ap_f"))
        seeded_store.mark_failed("ap_f")
        result = runner.invoke(
            _approvals_cmd,
            [
                "list",
                "--status",
                "failed",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert "ap_f" in result.output
        assert "ap_p" not in result.output

    def test_orphaned_row_gets_badge(self, runner: CliRunner, project_root_with_store: Path, seeded_store) -> None:
        seeded_store.create(_row(approval_id="ap_orph"))
        seeded_store.mark_orphaned("ap_orph")
        result = runner.invoke(
            _approvals_cmd,
            ["list", "--project-root", str(project_root_with_store)],
        )
        # The badge marker is appended to the status column.
        assert "[orphaned]" in result.output

    def test_missing_handle_gets_badge(self, runner: CliRunner, project_root_with_store: Path, seeded_store) -> None:
        seeded_store.create(_row(approval_id="ap_no_handle", handle=None))
        result = runner.invoke(
            _approvals_cmd,
            ["list", "--project-root", str(project_root_with_store)],
        )
        assert "[handle_state=missing]" in result.output

    def test_help_lists_failed_status(self, runner: CliRunner) -> None:
        """The status-help text must mention ``failed`` so users know it
        exists."""
        result = runner.invoke(_approvals_cmd, ["list", "--help"])
        assert result.exit_code == 0
        assert "failed" in result.output.lower()


# ---------------------------------------------------------------------------
# `abt approvals show`
# ---------------------------------------------------------------------------


class TestShowCommand:
    def test_show_unknown_id_exits_nonzero_with_message(self, runner: CliRunner, project_root_with_store: Path) -> None:
        result = runner.invoke(
            _approvals_cmd,
            ["show", "ap_ghost", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 1
        assert "ap_ghost" in result.output
        assert "not found" in result.output

    def test_show_prints_all_audit_fields(self, runner: CliRunner, project_root_with_store: Path, seeded_store) -> None:
        seeded_store.create(
            _row(
                approval_id="ap_seen",
                handle={"channel": "C1", "ts": "1.0"},
            )
        )
        result = runner.invoke(
            _approvals_cmd,
            ["show", "ap_seen", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 0, result.output
        for label in (
            "approval_id:",
            "status:",
            "agent:",
            "tool:",
            "resource:",
            "thread_id:",
            "prompt_index:",
            "created_at:",
            "decided_at:",
            "decided_by:",
            "decision:",
            "handle:",
        ):
            assert label in result.output
        assert "ap_seen" in result.output
        assert "C1" in result.output

    def test_show_renders_em_dash_for_undecided(
        self, runner: CliRunner, project_root_with_store: Path, seeded_store
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen"))
        result = runner.invoke(
            _approvals_cmd,
            ["show", "ap_pen", "--project-root", str(project_root_with_store)],
        )
        # Pending row has no decision — must print the em-dash placeholder.
        assert "decision:       —" in result.output


# ---------------------------------------------------------------------------
# `abt approvals poll`
# ---------------------------------------------------------------------------


class _StubAdapter:
    """Minimal adapter — only ``poll`` is invoked by the CLI."""

    def __init__(self, result: ApprovalPollResult) -> None:
        self._result = result

    async def poll(
        self,
        handle: dict,
        approval_id: str,
        *,
        config: Any,
        options: Any,
        allowed: AuthorizedApprovers,
    ) -> ApprovalPollResult:
        return self._result


class _StubResolved:
    def __init__(self, result: ApprovalPollResult) -> None:
        self.adapter_cls = lambda: _StubAdapter(result)
        self.config = object()
        self.options = object()
        self.allowed_approvers = AuthorizedApprovers(users=["U_ALICE"])


#: A provider registered only by its decorator in the project's ``providers/`` directory (no entry point).
_PROJECT_PROVIDER = """
from pydantic import BaseModel

from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.models import ApprovalPollResult, EmptyOptions
from abt.infra.approvals.registry import external_approval_for


class LocalFileConfig(BaseModel):
    dir: str = "target/local_approvals"


@external_approval_for("local_file")
class LocalFileApproval(BaseExternalApproval):
    ConfigSchema = LocalFileConfig
    OptionsSchema = EmptyOptions

    async def post(self, req, approval_id, *, config, options):
        return {}

    async def fetch_decision(self, handle, *, config, options):
        return ApprovalPollResult.decided(approved=True, decided_by="U_LOCAL")

    async def update_resolved(self, handle, decision, decided_by, *, config, options):
        return None
"""


class TestPollCommand:
    @pytest.fixture(autouse=True)
    def _compiled_manifest(self, project_root_with_store: Path) -> None:
        """``abt approvals poll`` reads ``approvals:`` from the compiled ``target/manifest.json``."""
        from abt.artifacts import ManifestMetadata, WritableManifest, write_manifest
        from abt.artifacts.models import CompiledProjectConfig

        meta = ManifestMetadata(
            abt_version="0", generated_at="2026-01-01T00:00:00+00:00", invocation_id="i", project_name="p"
        )
        manifest = WritableManifest(
            metadata=meta,
            agents={},
            parent_map={},
            child_map={},
            skills=[],
            mcps=[],
            contexts=[],
            project_config=CompiledProjectConfig(
                approvals={
                    "resources": {"local_gate": {"type": "local_file", "allowed_approvers": {"users": ["U_LOCAL"]}}}
                }
            ),
        )
        from abt.commands.compile import workspace_manifest_path
        from abt.project import ProjectContext

        # Same resolution as the command (honours any active workspace override).
        write_manifest(manifest, workspace_manifest_path(ProjectContext.from_root(project_root_with_store)))

    def test_unknown_id_exits_nonzero(self, runner: CliRunner, project_root_with_store: Path) -> None:
        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_ghost", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_already_resolved_short_circuits_no_adapter_call(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        """A resolved row must not be polled — that would invoke the network
        unnecessarily and could rewrite stale state."""
        seeded_store.create(_row(approval_id="ap_done"))
        seeded_store.update_decision("ap_done", ApprovalDecision.approved, "U")
        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_done", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 0
        assert "nothing to poll" in result.output

    def test_pending_row_with_decision_prints_decision(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen", handle={"channel": "C1", "ts": "1.0"}))
        # Patch the lazily-imported resolver inside ``_run`` so it returns
        # our stub.  The CLI imports the symbol inside the async function,
        # so patch the source module the import resolves against.
        from abt.infra.approvals import resource as resource_mod

        monkeypatch.setattr(
            resource_mod,
            "resolve_approval_resource_by_name",
            lambda name, **_: _StubResolved(ApprovalPollResult.decided(approved=True, decided_by="U_ALICE")),
        )

        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_pen", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 0, result.output
        assert "approved" in result.output
        assert "U_ALICE" in result.output
        # The CLI must remind the user to re-dispatch to actually resume.
        assert "abt dispatch" in result.output

    def test_pending_row_without_handle_warns(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """F7 — when ``post()`` failed there is no handle to poll against.
        The CLI must surface that explicitly instead of crashing."""
        seeded_store.create(_row(approval_id="ap_no_handle", handle=None))
        from abt.infra.approvals import resource as resource_mod

        monkeypatch.setattr(
            resource_mod,
            "resolve_approval_resource_by_name",
            lambda name, **_: _StubResolved(ApprovalPollResult.pending()),
        )

        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_no_handle", "--project-root", str(project_root_with_store)],
        )
        # Returns 0 (handled gracefully) but the text mentions F7 path.
        assert "no handle" in result.output.lower()

    def test_resolver_failure_exits_nonzero(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen"))
        from abt.infra.approvals import resource as resource_mod

        def _boom(name: str, **_: Any) -> Any:
            raise RuntimeError("config invalid")

        monkeypatch.setattr(resource_mod, "resolve_approval_resource_by_name", _boom)
        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_pen", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 1
        assert "Could not resolve resource" in result.output

    def test_activates_project_profile_before_resolving(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression: poll resolves the adapter's ConfigSchema (e.g. Slack's
        bot_token) via resolve_approval_resource_by_name, which reads
        credentials off the *active* profile. Without activating the project
        first, profile-sourced credentials never merge in and a real run
        fails with a confusing "Field required" error even when the project
        is otherwise fine. list/show/cancel/resume don't need this — they
        never touch adapter config, only the store."""
        seeded_store.create(_row(approval_id="ap_pen"))
        from abt.infra.approvals import resource as resource_mod

        monkeypatch.setattr(
            resource_mod,
            "resolve_approval_resource_by_name",
            lambda name, **_: _StubResolved(ApprovalPollResult.pending()),
        )

        calls: list[dict[str, Any]] = []

        def _spy(root: Any, **kwargs: Any) -> None:
            calls.append({"root": root, **kwargs})

        # ``safe_activate_project`` is imported lazily inside _poll_cmd, so patch
        # the module it's actually sourced from (abt.runtime_context), not the
        # abt.cli.approvals namespace it's called from.
        import abt.runtime_context as runtime_context_mod

        monkeypatch.setattr(runtime_context_mod, "safe_activate_project", _spy)

        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_pen", "--project-root", str(project_root_with_store), "--target", "prod"],
        )
        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        assert calls[0]["root"] == project_root_with_store.absolute()
        assert calls[0]["target"] == "prod"

    def test_still_pending_prints_pending_message(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen", handle={"channel": "C1"}))
        from abt.infra.approvals import resource as resource_mod

        monkeypatch.setattr(
            resource_mod,
            "resolve_approval_resource_by_name",
            lambda name, **_: _StubResolved(ApprovalPollResult.pending()),
        )
        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_pen", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 0
        assert "Still pending" in result.output

    def test_resolves_a_provider_from_the_project_providers_dir(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        """A provider in ``providers/`` resolves for poll as it does for ``abt dispatch``."""
        (project_root_with_store / "providers").mkdir()
        (project_root_with_store / "providers" / "local_file_approval.py").write_text(
            _PROJECT_PROVIDER, encoding="utf-8"
        )
        seeded_store.create(_row(approval_id="ap_local", resource_name="local_gate", handle={"path": "unused"}))

        result = runner.invoke(
            _approvals_cmd,
            ["poll", "ap_local", "--project-root", str(project_root_with_store)],
        )

        assert result.exit_code == 0, result.output
        assert "approved by 'U_LOCAL'" in result.output


# ---------------------------------------------------------------------------
# `abt approvals resume`
# ---------------------------------------------------------------------------


class TestResumeCommand:
    def test_neither_action_flag_errors(self, runner: CliRunner, project_root_with_store: Path) -> None:
        result = runner.invoke(
            _approvals_cmd,
            [
                "resume",
                "ap_x",
                "--by",
                "U",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 1
        assert "--approve or --deny" in result.output

    def test_unknown_id_exits_nonzero(self, runner: CliRunner, project_root_with_store: Path) -> None:
        result = runner.invoke(
            _approvals_cmd,
            [
                "resume",
                "ap_ghost",
                "--approve",
                "--by",
                "U",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_already_resolved_is_idempotent(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        """F11 — re-running resume on a resolved row must not overwrite the
        original verdict; it just reports the previous decision and exits 0."""
        seeded_store.create(_row(approval_id="ap_done"))
        seeded_store.update_decision("ap_done", ApprovalDecision.approved, "U_FIRST")

        result = runner.invoke(
            _approvals_cmd,
            [
                "resume",
                "ap_done",
                "--deny",
                "--by",
                "U_SECOND",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0
        assert "Already" in result.output
        assert "U_FIRST" in result.output
        # The store must NOT have been overwritten.
        row = seeded_store.get("ap_done")
        assert row.decision == ApprovalDecision.approved
        assert row.decided_by == "U_FIRST"

    def test_approve_sets_decision_in_store(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "resume",
                "ap_pen",
                "--approve",
                "--by",
                "U_ALICE",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "approved" in result.output
        assert "U_ALICE" in result.output
        assert "abt dispatch" in result.output  # reminder
        row = seeded_store.get("ap_pen")
        assert row.decision == ApprovalDecision.approved
        assert row.decided_by == "U_ALICE"

    def test_deny_sets_decision_in_store(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "resume",
                "ap_pen",
                "--deny",
                "--by",
                "U_BOB",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0
        assert "denied" in result.output
        row = seeded_store.get("ap_pen")
        assert row.decision == ApprovalDecision.denied

    def test_forced_decision_stays_pending_so_dispatch_can_answer_the_paused_graph(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        """The dispatch resume phase only reads pending rows; resolving here would leave the interrupt unanswered."""
        seeded_store.create(_row(approval_id="ap_pen", thread_id="thr_x"))
        args = ["resume", "ap_pen", "--deny", "--by", "U_BOB", "--project-root", str(project_root_with_store)]
        first = runner.invoke(_approvals_cmd, args)
        assert first.exit_code == 0
        assert "abt dispatch -s wf_x" in first.output
        assert "same --thread-id" in first.output

        assert [r.approval_id for r in seeded_store.list_pending_for_thread("thr_x")] == ["ap_pen"]
        again = runner.invoke(_approvals_cmd, [*args[:2], "--approve", *args[3:]])
        assert "Already" in again.output
        assert seeded_store.get("ap_pen").decision == ApprovalDecision.denied


# ---------------------------------------------------------------------------
# `abt approvals cancel`
# ---------------------------------------------------------------------------


class TestCancelCommand:
    def test_neither_filter_errors(self, runner: CliRunner, project_root_with_store: Path) -> None:
        result = runner.invoke(
            _approvals_cmd,
            ["cancel", "--project-root", str(project_root_with_store)],
        )
        assert result.exit_code == 1
        assert "--thread-id or an APPROVAL_ID" in result.output

    def test_cancel_specific_id_marks_row_cancelled(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "cancel",
                "ap_pen",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Cancelled ap_pen" in result.output
        row = seeded_store.get("ap_pen")
        assert row.status == ApprovalStatus.cancelled

    def test_cancel_thread_id_cancels_all_pending_for_thread(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_a", thread_id="thr_busy"))
        seeded_store.create(_row(approval_id="ap_b", thread_id="thr_busy"))
        seeded_store.create(_row(approval_id="ap_c", thread_id="thr_other"))

        result = runner.invoke(
            _approvals_cmd,
            [
                "cancel",
                "--thread-id",
                "thr_busy",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0
        assert "Cancelled ap_a" in result.output
        assert "Cancelled ap_b" in result.output
        assert "Cancelled ap_c" not in result.output  # different thread
        # Other thread untouched.
        assert seeded_store.get("ap_c").status == ApprovalStatus.pending

    def test_cancel_with_no_pending_in_thread_prints_noop(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        result = runner.invoke(
            _approvals_cmd,
            [
                "cancel",
                "--thread-id",
                "thr_empty",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0
        assert "No pending approvals to cancel." in result.output

    def test_cancel_default_prints_checkpoint_reminder(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        """The reminder explicitly tells the user the checkpoint is NOT
        auto-resumed and they must run ``abt dispatch`` again (or use
        ``abt approvals resume --deny``)."""
        seeded_store.create(_row(approval_id="ap_pen"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "cancel",
                "ap_pen",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0
        # Reminder must mention BOTH options the user has.
        assert "abt dispatch" in result.output
        assert "abt approvals resume --deny" in result.output

    def test_cancel_keep_checkpoint_suppresses_reminder(
        self,
        runner: CliRunner,
        project_root_with_store: Path,
        seeded_store,
    ) -> None:
        seeded_store.create(_row(approval_id="ap_pen"))
        result = runner.invoke(
            _approvals_cmd,
            [
                "cancel",
                "ap_pen",
                "--keep-checkpoint",
                "--project-root",
                str(project_root_with_store),
            ],
        )
        assert result.exit_code == 0
        assert "Cancelled ap_pen" in result.output
        assert "abt dispatch" not in result.output  # reminder suppressed
