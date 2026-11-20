"""Tests for ``abt.integrations.databricks.jobs``."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.integrations.databricks.jobs import (
    cancel_run,
    format_job_markdown,
    format_job_runs_markdown,
    format_run_markdown,
    format_run_output_markdown,
    get_job_info,
    get_run_info,
    get_run_output_info,
    list_job_runs,
    resolve_task_run_id,
    run_job_now,
)


def _mock_job() -> MagicMock:
    notebook_task = MagicMock()
    notebook_task.notebook_path = "/Repos/foo/bar"
    task = MagicMock()
    task.task_key = "etl"
    task.depends_on = []
    task.existing_cluster_id = "c1"
    task.job_cluster_key = None
    task.notebook_task = notebook_task
    task.sql_task = None
    task.pipeline_task = None

    settings = MagicMock()
    settings.name = "daily-etl"
    settings.description = "ETL job"
    settings.creator_user_name = "bob"
    settings.created_time = 1_700_000_000_000
    settings.schedule = None
    settings.max_concurrent_runs = 1
    settings.tags = {"env": "prod"}
    settings.tasks = [task]

    job = MagicMock()
    job.job_id = 123
    job.settings = settings
    return job


def test_get_job_info_and_format() -> None:
    mock_client = MagicMock()
    mock_client.jobs.get.return_value = _mock_job()

    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        info = get_job_info("123")

    assert info["name"] == "daily-etl"
    assert info["tasks"][0]["notebook_path"] == "/Repos/foo/bar"
    md = format_job_markdown(info)
    assert "daily-etl" in md
    assert "/Repos/foo/bar" in md


def test_get_run_info_and_format() -> None:
    run_task = MagicMock()
    run_task.task_key = "etl"
    run_task.run_id = 999
    run_task.state = MagicMock(value="TERMINATED")
    run_task.result_state = MagicMock(value="FAILED")
    run_task.life_cycle_state = MagicMock(value="TERMINATED")
    run_task.cluster_instance = MagicMock(cluster_id="0521-120009-tryk60b0")
    run_task.existing_cluster_id = None

    run = MagicMock()
    run.run_id = 456
    run.job_id = 123
    run.run_name = "run-456"
    run.state = MagicMock(value="TERMINATED")
    run.result_state = MagicMock(value="FAILED")
    run.start_time = 1_700_000_000_000
    run.end_time = 1_700_000_100_000
    run.tasks = [run_task]

    mock_client = MagicMock()
    mock_client.jobs.get_run.return_value = run

    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        info = get_run_info("456")

    assert info["run_id"] == 456
    assert info["tasks"][0]["cluster_id"] == "0521-120009-tryk60b0"
    assert "dbc.example.com/#job/123/run/456" in info["run_page_url"]
    md = format_run_markdown(info)
    assert "FAILED" in md
    assert "0521-120009-tryk60b0" in md


def test_list_job_runs() -> None:
    run = MagicMock()
    run.run_id = 1
    run.state = MagicMock(value="TERMINATED")
    run.result_state = MagicMock(value="SUCCESS")
    run.start_time = 100

    mock_client = MagicMock()
    mock_client.jobs.list_runs.return_value = [run]

    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        runs, more = list_job_runs("123", limit=5)

    assert len(runs) == 1
    assert more is False
    md = format_job_runs_markdown(runs, job_id=123)
    assert "Run 1" in md


def test_resolve_task_run_id_single_task() -> None:
    run_task = MagicMock()
    run_task.task_key = "etl"
    run_task.run_id = 456

    run = MagicMock()
    run.tasks = [run_task]

    mock_client = MagicMock()
    mock_client.jobs.get_run.return_value = run

    with patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client):
        task_run_id, task_key = resolve_task_run_id(456)

    assert task_run_id == 456
    assert task_key == "etl"


def test_resolve_task_run_id_multi_task() -> None:
    tasks = []
    for key, rid in (("a", 100), ("b", 200)):
        t = MagicMock()
        t.task_key = key
        t.run_id = rid
        tasks.append(t)

    run = MagicMock()
    run.tasks = tasks

    mock_client = MagicMock()
    mock_client.jobs.get_run.return_value = run

    with patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client):
        task_run_id, task_key = resolve_task_run_id(100)
        assert task_run_id == 100
        assert task_key == "a"

        with pytest.raises(ValueError, match="Multi-task run 999"):
            resolve_task_run_id(999)


def test_get_run_output_info_and_format() -> None:
    run_task = MagicMock()
    run_task.task_key = "etl"
    run_task.run_id = 456

    run = MagicMock()
    run.tasks = [run_task]

    output = MagicMock()
    output.logs = "hello stdout\nline two"
    output.logs_truncated = False
    output.error = None
    output.error_trace = None
    output.info = None
    output.notebook_output = None
    output.sql_output = None

    mock_client = MagicMock()
    mock_client.jobs.get_run.return_value = run
    mock_client.jobs.get_run_output.return_value = output

    with patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client):
        info = get_run_output_info(456)

    assert info["logs"] == "hello stdout\nline two"
    md = format_run_output_markdown(info)
    assert "hello stdout" in md
    assert "## Logs" in md


def test_cancel_run_and_run_job_now() -> None:
    mock_client = MagicMock()
    mock_client.jobs.run_now.return_value = MagicMock(run_id=789)

    with patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client):
        assert "456" in cancel_run(456)
        out = run_job_now(123)

    mock_client.jobs.cancel_run.assert_called_once_with(run_id=456)
    mock_client.jobs.run_now.assert_called_once_with(job_id=123)
    assert "789" in out


def test_get_job_info_reads_creator_from_the_job_not_its_settings() -> None:
    """Regression: creator and created time live on ``Job``; ``JobSettings`` has neither, so reading them
    from settings raised AttributeError for every real job (MagicMock settings hid it)."""
    from databricks.sdk.service import compute, jobs

    job = jobs.Job(
        job_id=123,
        creator_user_name="bob@example.com",
        created_time=1_700_000_000_000,
        settings=jobs.JobSettings(
            name="daily-etl",
            parameters=[jobs.JobParameterDefinition(name="env", default="prod")],
            job_clusters=[
                jobs.JobCluster(
                    job_cluster_key="main",
                    new_cluster=compute.ClusterSpec(
                        spark_version="15.4.x-scala2.12",
                        node_type_id="m5.xlarge",
                        autoscale=compute.AutoScale(min_workers=2, max_workers=8),
                    ),
                )
            ],
            tasks=[jobs.Task(task_key="etl", notebook_task=jobs.NotebookTask(notebook_path="/Repos/x"))],
        ),
    )
    mock_client = MagicMock()
    mock_client.jobs.get.return_value = job
    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        md = format_job_markdown(get_job_info("123"))

    assert "bob@example.com" in md
    assert "env='prod'" in md
    assert "main" in md
    assert "workers=2–8" in md


def test_get_run_info_explains_why_the_run_failed() -> None:
    """The termination message is the answer to 'why did it fail'; run_get used to print only the state."""
    from databricks.sdk.service import jobs

    def _status(message: str, code: jobs.TerminationCodeCode) -> jobs.RunStatus:
        return jobs.RunStatus(
            state=jobs.RunLifecycleStateV2State.TERMINATED,
            termination_details=jobs.TerminationDetails(code=code, message=message),
        )

    run = jobs.Run(
        run_id=456,
        job_id=123,
        status=_status("Task etl failed with message: boom", jobs.TerminationCodeCode.RUN_EXECUTION_ERROR),
        start_time=1_700_000_000_000,
        tasks=[
            jobs.RunTask(
                task_key="etl",
                run_id=789,
                status=_status("Workload failed, see run output", jobs.TerminationCodeCode.RUN_EXECUTION_ERROR),
            )
        ],
    )
    mock_client = MagicMock()
    mock_client.jobs.get_run.return_value = run
    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        md = format_run_markdown(get_run_info("456"))

    assert "Why**: Task etl failed with message: boom (RUN_EXECUTION_ERROR)" in md
    assert "etl**:" in md
    assert "Workload failed, see run output" in md
    assert "Start**: 2023-11-14T22:13:20Z" in md


def test_list_job_runs_stops_reading_at_the_cap() -> None:
    """Regression: the SDK iterator pages through every run of a job, so ``limit`` used to be a page size and a
    busy job returned hundreds of runs (315k characters for limit=25)."""
    consumed = 0

    def _endless_runs():
        nonlocal consumed
        for run_id in range(10_000):
            consumed += 1
            yield MagicMock(run_id=run_id, job_id=1, start_time=1_700_000_000_000, run_page_url="")

    mock_client = MagicMock()
    mock_client.jobs.list_runs.side_effect = lambda **_: _endless_runs()
    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        runs, more = list_job_runs("1", limit=5)

    assert len(runs) == 5
    assert more is True
    assert consumed == 6
    assert mock_client.jobs.list_runs.call_args.kwargs["limit"] == 6
    assert "more exist" in format_job_runs_markdown(runs, job_id=1, more=more)


def test_list_job_runs_never_asks_the_api_for_more_than_one_page() -> None:
    """The API rejects a page size above 25, so limit=100 must not be forwarded as the page size."""
    mock_client = MagicMock()
    mock_client.jobs.list_runs.return_value = []
    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        list_job_runs("1", limit=100)

    assert mock_client.jobs.list_runs.call_args.kwargs["limit"] == 25


def test_run_output_strips_terminal_colour_codes() -> None:
    """Notebook tracebacks are colour-coded; the escapes burned the 8,000-character budget."""
    info = {
        "task_run_id": 1,
        "error": "\x1b[0;31mAnalysisException\x1b[0m: boom",
        "error_trace": "\x1b[0;31m----\x1b[0m\nFile \x1b[0;32m<cmd>\x1b[0m",
    }
    md = format_run_output_markdown(info)
    assert "\x1b" not in md
    assert "AnalysisException: boom" in md


def test_list_job_runs_forwards_the_start_time_window() -> None:
    """Without a window the newest runs crowd out the day the user is asking about."""
    mock_client = MagicMock()
    mock_client.jobs.list_runs.return_value = []
    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        list_job_runs("1", start_time_from=1_000, start_time_to=2_000)

    kwargs = mock_client.jobs.list_runs.call_args.kwargs
    assert (kwargs["start_time_from"], kwargs["start_time_to"]) == (1_000, 2_000)


def test_run_get_shows_the_pipeline_behind_a_pipeline_task() -> None:
    """A pipeline task has no logs; its id is the only way to reach the real failure."""
    from databricks.sdk.service import jobs

    run = jobs.Run(
        run_id=1,
        job_id=2,
        tasks=[jobs.RunTask(task_key="ingest", run_id=3, pipeline_task=jobs.PipelineTask(pipeline_id="pipe-9"))],
    )
    mock_client = MagicMock()
    mock_client.jobs.get_run.return_value = run
    with (
        patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client),
        patch("abt.integrations.databricks.jobs.get_databricks_host", return_value="https://dbc.example.com"),
    ):
        md = format_run_markdown(get_run_info("1"))

    assert "pipeline=pipe-9" in md


def test_run_output_keeps_the_end_of_a_long_trace_and_log() -> None:
    """Regression: only the first characters were kept, so the exception at the end of a trace was cut off."""
    info = {
        "task_run_id": 1,
        "error_trace": "Traceback start\n" + "frame\n" * 5000 + "ValueError: the real cause",
        "logs": "driver start\n" + "line\n" * 20000 + "FATAL: out of memory",
    }
    md = format_run_output_markdown(info)
    assert "ValueError: the real cause" in md
    assert "FATAL: out of memory" in md
    assert "characters cut from the middle" in md


def test_run_output_reports_the_child_run_and_where_missing_logs_live() -> None:
    from databricks.sdk.service import jobs

    output = jobs.RunOutput(run_job_output=jobs.RunJobOutput(run_id=777))
    mock_client = MagicMock()
    mock_client.jobs.get_run_output.return_value = output
    mock_client.jobs.get_run.return_value = jobs.Run(run_id=5, tasks=[jobs.RunTask(task_key="t", run_id=5)])
    with patch("abt.integrations.databricks.jobs.get_databricks_client", return_value=mock_client):
        md = format_run_output_markdown(get_run_output_info(5))

    assert "Child run**: 777" in md

    bare = format_run_output_markdown({"task_run_id": 5})
    assert "databricks_pipeline_events_list" in bare
