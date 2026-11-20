"""CLI option-parsing + wiring smoke tests for `abt watch produce` and `abt watch consume`.

Guards against signature regressions (a decorator attaching no Click options
while the handler declares required params -> TypeError on invoke) and checks
that each command wires the right sink/dedup/queue objects into its runner.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner


class TestProduceCommand:
    def _invoke(self, args: list[str], *, ping_ok: bool = True):
        from abt.cli.watch.produce import produce_command

        fake_queue = MagicMock()
        fake_queue.ping = AsyncMock(side_effect=None if ping_ok else ConnectionError("refused"))
        fake_queue.close = AsyncMock(return_value=None)

        fake_leader_runner = MagicMock()
        fake_leader_runner.run = AsyncMock(return_value=None)
        fake_leader_runner.stop = AsyncMock(return_value=None)
        fake_leader_runner.queue = fake_queue

        fake_watch_runner = MagicMock()

        with (
            patch("abt.watch.queue.RedisQueue", return_value=fake_queue) as queue_ctor,
            patch("abt.watch.runner.WatchRunner", return_value=fake_watch_runner) as watch_runner_ctor,
            patch("abt.watch.leader.LeaderElectedRunner", return_value=fake_leader_runner) as leader_ctor,
            patch("abt.cli.watch._service.cli_file_log_capture"),
            patch("abt.cli.watch._service.resolve_workspace_base", return_value=Path(".")),
            # These tests forward flags to a mocked runner; entrypoint-name validation has its own tests.
            patch("abt.cli.watch.produce.require_known_entrypoints"),
        ):
            result = CliRunner().invoke(produce_command, args)
        return result, leader_ctor, watch_runner_ctor, queue_ctor, fake_queue

    def test_requires_selector_or_all(self) -> None:
        result, *_ = self._invoke(["--queue", "redis://x:6379"])
        assert result.exit_code != 0
        assert "--all" in result.output

    def test_requires_queue(self) -> None:
        result, *_ = self._invoke(["--all"])
        assert result.exit_code != 0

    def test_tags_alone_accepted_without_all_or_entrypoints(self) -> None:
        """``--tags`` is a bounded selection on its own — doesn't require ``--all`` too."""
        result, leader_ctor, watch_runner_ctor, _q, _fq = self._invoke(
            ["--tags", "team:infra", "--queue", "redis://x:6379"]
        )
        assert result.exit_code == 0, result.output
        factory = leader_ctor.call_args.args[0]
        factory()
        kwargs = watch_runner_ctor.call_args.kwargs
        assert kwargs["tag_filter"] == ["team:infra"]
        assert kwargs["entrypoint_selectors"] is None

    def test_fails_fast_on_unreachable_queue(self) -> None:
        result, *_ = self._invoke(["--all", "--queue", "redis://x:6379"], ping_ok=False)
        assert result.exit_code != 0
        assert "Cannot reach queue" in result.output
        assert "docker run" in result.output

    def test_parses_and_wires_sink_and_dedup(self) -> None:
        result, leader_ctor, watch_runner_ctor, queue_ctor, fake_queue = self._invoke(
            ["--all", "--queue", "redis://x:6379"]
        )
        assert result.exit_code == 0, result.output
        assert queue_ctor.called
        assert leader_ctor.called
        # The inner WatchRunner is built lazily by a factory only once leadership
        # is acquired — invoke it here to inspect what it wires up.
        factory = leader_ctor.call_args.args[0]
        factory()
        kwargs = watch_runner_ctor.call_args.kwargs
        assert kwargs["sink"] is not None
        assert kwargs["dedup"] is not None
        assert kwargs["health_port"] is None  # LeaderElectedRunner owns the health port
        fake_queue.ping.assert_awaited_once()
        fake_queue.close.assert_awaited_once()

    def test_selectors_and_tags_forwarded(self) -> None:
        _result, leader_ctor, watch_runner_ctor, _q, _fq = self._invoke(
            ["wf1", "wf2", "-t", "team:infra", "--queue", "redis://x:6379"]
        )
        factory = leader_ctor.call_args.args[0]
        factory()
        kwargs = watch_runner_ctor.call_args.kwargs
        assert kwargs["entrypoint_selectors"] == ["wf1", "wf2"]
        assert kwargs["tag_filter"] == ["team:infra"]

    def test_default_replica_group_derived_from_selection(self) -> None:
        _result, leader_ctor, _w, _q, _fq = self._invoke(["wf1", "--queue", "redis://x:6379"])
        assert leader_ctor.call_args.kwargs["group"] == "wf1"

    def test_replica_group_override(self) -> None:
        _result, leader_ctor, _w, _q, _fq = self._invoke(
            ["--all", "--queue", "redis://x:6379", "--replica-group", "custom-group"]
        )
        assert leader_ctor.call_args.kwargs["group"] == "custom-group"

    def test_lease_seconds_forwarded(self) -> None:
        _result, leader_ctor, _w, _q, _fq = self._invoke(["--all", "--queue", "redis://x:6379", "--lease-seconds", "5"])
        assert leader_ctor.call_args.kwargs["lease_seconds"] == 5.0

    def test_stream_maxlen_forwarded(self) -> None:
        _result, _leader_ctor, _w, queue_ctor, _fq = self._invoke(
            ["--all", "--queue", "redis://x:6379", "--stream-maxlen", "500"]
        )
        assert queue_ctor.call_args.kwargs["maxlen"] == 500

    def test_stream_maxlen_defaults_to_10000(self) -> None:
        _result, _leader_ctor, _w, queue_ctor, _fq = self._invoke(["--all", "--queue", "redis://x:6379"])
        assert queue_ctor.call_args.kwargs["maxlen"] == 10_000


class TestConsumeCommand:
    def _invoke(self, args: list[str], *, ping_ok: bool = True):
        from abt.cli.watch.consume import consume_command

        fake_queue = MagicMock()
        fake_queue.ping = AsyncMock(side_effect=None if ping_ok else ConnectionError("refused"))
        fake_queue.close = AsyncMock(return_value=None)

        fake_runner = MagicMock()
        fake_runner.run = AsyncMock(return_value=None)
        fake_runner.stop = AsyncMock(return_value=None)
        fake_runner.queue = fake_queue

        with (
            patch("abt.watch.queue.RedisQueue", return_value=fake_queue) as queue_ctor,
            patch("abt.watch.worker.WorkerRunner", return_value=fake_runner) as runner_ctor,
            patch("abt.cli.watch._service.cli_file_log_capture"),
            patch("abt.cli.watch._service.resolve_workspace_base", return_value=Path(".")),
        ):
            result = CliRunner().invoke(consume_command, args)
        return result, runner_ctor, queue_ctor, fake_queue

    def test_requires_queue(self) -> None:
        result, *_ = self._invoke([])
        assert result.exit_code != 0

    def test_fails_fast_on_unreachable_queue(self) -> None:
        result, *_ = self._invoke(["--queue", "redis://x:6379"], ping_ok=False)
        assert result.exit_code != 0
        assert "Cannot reach queue" in result.output

    def test_no_selector_flags_exist(self) -> None:
        """Workers are competing consumers by design — no -s/-t/--all surface at all."""
        from abt.cli.watch.consume import consume_command

        opt_names = {p.name for p in consume_command.params}
        assert "selectors" not in opt_names
        assert "watch_all" not in opt_names
        assert "tags" not in opt_names

    def test_parses_and_constructs_runner(self) -> None:
        result, runner_ctor, queue_ctor, fake_queue = self._invoke(
            ["--queue", "redis://x:6379", "--max-concurrent", "3", "--worker-id", "worker-a"]
        )
        assert result.exit_code == 0, result.output
        assert queue_ctor.called
        assert queue_ctor.call_args.kwargs["consumer_name"] == "worker-a"
        assert runner_ctor.called
        assert runner_ctor.call_args.kwargs["max_concurrent"] == 3
        fake_queue.ping.assert_awaited_once()
        fake_queue.close.assert_awaited_once()

    def test_serve_api_needs_a_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ABT_INVOKE_TOKEN", "tok")

        result, runner_ctor, *_ = self._invoke(["--queue", "redis://x:6379", "--serve-api"])

        assert result.exit_code != 0
        assert "--health-port" in result.output
        assert not runner_ctor.called

    def test_serve_api_refuses_to_start_without_a_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ABT_INVOKE_TOKEN", raising=False)

        result, runner_ctor, *_ = self._invoke(["--queue", "redis://x:6379", "--health-port", "8080", "--serve-api"])

        assert result.exit_code != 0
        assert "ABT_INVOKE_TOKEN" in result.output
        assert not runner_ctor.called

    def test_serve_api_forwards_the_token_and_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_TOKEN", " tok ")

        result, runner_ctor, *_ = self._invoke(
            ["--queue", "redis://x:6379", "--health-port", "8080", "--serve-api", "--invoke-token-env", "MY_TOKEN"]
        )

        assert result.exit_code == 0, result.output
        kwargs = runner_ctor.call_args.kwargs
        assert kwargs["health_port"] == 8080
        assert (kwargs["invoke_api"].token, kwargs["invoke_api"].allow_unauthenticated) == ("tok", False)

    def test_insecure_no_invoke_auth_lets_serve_api_start_without_a_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ABT_INVOKE_TOKEN", raising=False)

        result, runner_ctor, *_ = self._invoke(
            ["--queue", "redis://x:6379", "--health-port", "8080", "--serve-api", "--insecure-no-invoke-auth"]
        )

        assert result.exit_code == 0, result.output
        kwargs = runner_ctor.call_args.kwargs
        assert (kwargs["invoke_api"].token, kwargs["invoke_api"].allow_unauthenticated) == (None, True)

    def test_serve_api_limits_are_forwarded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ABT_INVOKE_TOKEN", "tok")

        result, runner_ctor, *_ = self._invoke(
            [
                "--queue",
                "redis://x:6379",
                "--health-port",
                "8080",
                "--serve-api",
                "--invoke-max-queue-lag",
                "50",
                "--invoke-run-ttl-seconds",
                "600",
                "--invoke-max-run-seconds",
                "120",
            ]
        )

        assert result.exit_code == 0, result.output
        kwargs = runner_ctor.call_args.kwargs
        assert (kwargs["invoke_api"].max_queue_lag, kwargs["invoke_api"].run_ttl_seconds) == (50, 600)
        assert kwargs["invoke_max_run_seconds"] == 120

    def test_serve_api_is_off_by_default(self) -> None:
        result, runner_ctor, *_ = self._invoke(["--queue", "redis://x:6379"])

        assert result.exit_code == 0, result.output
        assert runner_ctor.call_args.kwargs["invoke_api"] is None

    def test_publishes_profile_env_at_startup(self) -> None:
        """Regression, found via live testing: without this, LocalExecutor's
        AbtRunner has no profile env published anywhere in this process, so
        any workflow depending on profile-scoped env vars (MCP credential
        placeholders, etc.) fails to dispatch through a worker even though the
        identical dispatch succeeds via `abt watch` or plain `abt dispatch`."""
        mock_load_profile = MagicMock()
        with patch("abt.profiles.load_profile", mock_load_profile):
            result, *_ = self._invoke(["--queue", "redis://x:6379"])

        assert result.exit_code == 0, result.output
        mock_load_profile.assert_called_once()
        assert mock_load_profile.call_args.kwargs.get("publish_env") is True

    def test_publishes_the_selected_target(self) -> None:
        mock_load_profile = MagicMock()
        with patch("abt.profiles.load_profile", mock_load_profile):
            result, *_ = self._invoke(["--queue", "redis://x:6379", "--target", "prod", "--profiles-dir", "cfg"])

        assert result.exit_code == 0, result.output
        assert mock_load_profile.call_args.kwargs["target"] == "prod"
        assert mock_load_profile.call_args.kwargs["profiles_dir"] == "cfg"

    def test_missing_profiles_yaml_does_not_prevent_worker_startup(self) -> None:
        """Best-effort: a project with no profiles.yaml (or a broken one) must
        not stop the worker from starting — dispatch may still work if the
        workflow needs no profile-scoped credentials."""
        with patch("abt.profiles.load_profile", side_effect=FileNotFoundError("no profiles.yaml")):
            result, *_ = self._invoke(["--queue", "redis://x:6379"])

        assert result.exit_code == 0, result.output

    def test_debug_flag_accepted(self) -> None:
        result, *_ = self._invoke(["--queue", "redis://x:6379", "--debug"])
        assert result.exit_code == 0, result.output

    def test_acks_late_forwards_reclaim_and_completed_ttl_to_queue(self) -> None:
        result, _runner_ctor, queue_ctor, _fake_queue = self._invoke(
            [
                "--queue",
                "redis://x:6379",
                "--acks-late",
                "--reclaim-idle-seconds",
                "60",
                "--completed-ttl-seconds",
                "120",
            ]
        )
        assert result.exit_code == 0, result.output
        assert queue_ctor.call_args.kwargs["acks_late"] is True
        assert queue_ctor.call_args.kwargs["reclaim_idle_seconds"] == 60.0
        assert queue_ctor.call_args.kwargs["completed_ttl_seconds"] == 120.0

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_rejects_a_non_positive_reclaim_window(self, value: str) -> None:
        result, *_ = self._invoke(["--queue", "redis://x:6379", "--acks-late", "--reclaim-idle-seconds", value])

        assert result.exit_code != 0
        assert "--reclaim-idle-seconds" in result.output

    def test_rejects_completed_ttl_not_greater_than_reclaim_idle(self) -> None:
        """A marker that can expire before a redelivered duplicate checks it defeats
        the point — fail fast at startup rather than silently reopening the
        duplicate-run window this option exists to close."""
        result, *_ = self._invoke(
            [
                "--queue",
                "redis://x:6379",
                "--acks-late",
                "--reclaim-idle-seconds",
                "300",
                "--completed-ttl-seconds",
                "300",
            ]
        )
        assert result.exit_code != 0
        assert "--completed-ttl-seconds must be greater than --reclaim-idle-seconds" in result.output

    def test_completed_ttl_not_validated_when_acks_late_is_off(self) -> None:
        """The invariant only matters under acks_late — the default (no acks_late)
        path must not reject a mismatched pair it never uses."""
        result, *_ = self._invoke(
            ["--queue", "redis://x:6379", "--reclaim-idle-seconds", "300", "--completed-ttl-seconds", "1"]
        )
        assert result.exit_code == 0, result.output

    def test_retention_defaults_build_an_enabled_policy(self) -> None:
        _result, runner_ctor, _queue_ctor, _fq = self._invoke(["--queue", "redis://x:6379"])

        policy = runner_ctor.call_args.kwargs["run_retention"]
        assert policy is not None
        assert policy.enabled
        assert policy.keep == 20
        assert policy.older_than_days == 1.0  # 24h, converted to days
        assert policy.max_total_bytes == 512 * 1024 * 1024
        assert policy.keep_failed == 10
        assert policy.reclaim_repos is True
        assert policy.sweep_interval == 60.0

    def test_no_prune_flag_disables_retention(self) -> None:
        """Off means off: an operator debugging a bad run must be able to stop the
        worker deleting the evidence."""
        _result, runner_ctor, _queue_ctor, _fq = self._invoke(["--queue", "redis://x:6379", "--no-prune-run-results"])

        assert runner_ctor.call_args.kwargs["run_retention"] is None

    def test_retention_flags_are_honoured(self) -> None:
        _result, runner_ctor, _queue_ctor, _fq = self._invoke(
            [
                "--queue",
                "redis://x:6379",
                "--keep-runs",
                "3",
                "--run-results-max-age-hours",
                "12",
                "--run-results-max-total-mb",
                "64",
            ]
        )

        policy = runner_ctor.call_args.kwargs["run_retention"]
        assert policy.keep == 3
        assert policy.older_than_days == 0.5
        assert policy.max_total_bytes == 64 * 1024 * 1024

    def test_retention_reads_abt_yaml(self, tmp_path: Path) -> None:
        """The reference deployment tunes workers in the project's ``abt.yaml``, not on the command line."""
        (tmp_path / "abt.yaml").write_text(
            "config:\n  watch:\n    retention:\n      keep_runs: 7\n      max_total_mb: 128\n", encoding="utf-8"
        )

        _result, runner_ctor, _queue_ctor, _fq = self._invoke(
            ["--queue", "redis://x:6379", "--project-root", str(tmp_path)]
        )

        policy = runner_ctor.call_args.kwargs["run_retention"]
        assert policy.keep == 7
        assert policy.max_total_bytes == 128 * 1024 * 1024
        assert policy.keep_failed == 10

    def test_retention_flag_beats_abt_yaml(self, tmp_path: Path) -> None:
        (tmp_path / "abt.yaml").write_text("config:\n  watch:\n    retention:\n      keep_runs: 7\n", encoding="utf-8")

        _result, runner_ctor, _queue_ctor, _fq = self._invoke(
            ["--queue", "redis://x:6379", "--project-root", str(tmp_path), "--keep-runs", "3"]
        )

        assert runner_ctor.call_args.kwargs["run_retention"].keep == 3

    def test_retention_can_be_turned_off_in_abt_yaml(self, tmp_path: Path) -> None:
        (tmp_path / "abt.yaml").write_text("config:\n  watch:\n    retention:\n      prune: false\n", encoding="utf-8")

        _result, runner_ctor, _queue_ctor, _fq = self._invoke(
            ["--queue", "redis://x:6379", "--project-root", str(tmp_path)]
        )

        assert runner_ctor.call_args.kwargs["run_retention"] is None


class TestEntrypointNameValidation:
    """A named entrypoint that no workflow ``trigger:`` binds is a usage error, not a watcher with zero sources."""

    @staticmethod
    def _project(root: Path) -> None:
        (root / "abt.yaml").write_text("name: t\n", encoding="utf-8")
        (root / "agents").mkdir()
        (root / "agents" / "hello.md").write_text("---\ndescription: d\n---\n\nBody\n", encoding="utf-8")
        (root / "triggers").mkdir()
        (root / "triggers" / "tick.yaml").write_text(
            "name: tick\ntype: cron\nconfig:\n  schedule: '* * * * *'\nenabled: true\n", encoding="utf-8"
        )
        (root / "workflows").mkdir()
        (root / "workflows" / "greet.yaml").write_text("trigger: tick\nsteps: [hello]\n", encoding="utf-8")
        (root / "workflows" / "manual.yaml").write_text("steps: [hello]\n", encoding="utf-8")

    @pytest.mark.parametrize("subcommand", ["run", "produce"])
    def test_unknown_name_lists_triggered_entrypoints(self, tmp_path: Path, subcommand: str) -> None:
        from abt.cli.watch import watch_group

        self._project(tmp_path)
        args = [subcommand, "nosuch", "--project-root", str(tmp_path)]
        if subcommand == "produce":
            args += ["--queue", "redis://x:6379"]
        # Mocked so a regression fails the assertions below instead of starting a real, never-exiting watcher.
        with patch("abt.watch.runner.WatchRunner"), patch("abt.cli.watch.run.cli_file_log_capture"):
            result = CliRunner().invoke(watch_group, args)

        assert result.exit_code == 2
        assert "'nosuch' is not a workflow" in result.output
        assert "Workflows with a trigger: greet" in result.output

    def test_workflow_without_trigger_is_named_as_such(self, tmp_path: Path) -> None:
        from abt.cli.watch import watch_group

        self._project(tmp_path)
        with patch("abt.watch.runner.WatchRunner"), patch("abt.cli.watch.run.cli_file_log_capture"):
            result = CliRunner().invoke(watch_group, ["run", "manual", "--project-root", str(tmp_path)])

        assert result.exit_code == 2
        assert "'manual' has no `trigger:`" in result.output

    def test_known_triggered_workflow_passes_the_check(self, tmp_path: Path) -> None:
        from abt.cli.watch._service import require_known_entrypoints

        self._project(tmp_path)
        require_known_entrypoints(tmp_path, ("greet",))


class TestMissingQueueExtra:
    """Without the ``queue`` extra the service stops with a typed error, not an ImportError traceback."""

    def test_run_watch_service_turns_the_missing_extra_into_a_typed_error(self) -> None:
        from abt.cli.watch._service import run_watch_service
        from abt.exceptions import RuntimeExecutionError
        from abt.watch.queue import QueueExtraMissingError

        def _build() -> None:
            raise QueueExtraMissingError("needs the 'queue' extra. Install with: uv pip install 'abt-core[queue] ...'")

        with (
            patch("abt.cli.watch._service.cli_file_log_capture"),
            patch("abt.cli.watch._service.resolve_workspace_base", return_value=Path(".")),
            pytest.raises(RuntimeExecutionError, match="'queue' extra") as exc_info,
        ):
            run_watch_service("Worker", project_root=".", debug=False, queue_url="redis://x:6379", build_runner=_build)
        assert exc_info.value.exit_code == 2

    def test_any_other_build_failure_still_closes_the_event_loop(self) -> None:
        import asyncio

        from abt.cli.watch._service import run_watch_service

        loops: list[asyncio.AbstractEventLoop] = []
        real_new_loop = asyncio.new_event_loop

        def _tracked() -> asyncio.AbstractEventLoop:
            loops.append(real_new_loop())
            return loops[-1]

        def _build() -> None:
            raise ValueError("bad queue url")

        with (
            patch("abt.cli.watch._service.cli_file_log_capture"),
            patch("abt.cli.watch._service.resolve_workspace_base", return_value=Path(".")),
            patch("abt.cli.watch._service.asyncio.new_event_loop", _tracked),
            pytest.raises(ValueError, match="bad queue url"),
        ):
            run_watch_service("Worker", project_root=".", debug=False, queue_url="redis://x:6379", build_runner=_build)
        assert loops
        assert all(loop.is_closed() for loop in loops)

    def test_import_redis_raises_the_dedicated_type(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sys

        from abt.watch.queue import QueueExtraMissingError, _import_redis

        monkeypatch.setitem(sys.modules, "redis.asyncio", None)
        with pytest.raises(QueueExtraMissingError, match="abt-core\\[queue\\]"):
            _import_redis()
