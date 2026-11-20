"""Databricks job definitions, runs, and run listing via databricks-sdk."""

from __future__ import annotations

from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client, get_databricks_host
from abt.integrations.databricks.utils import (
    build_job_page_url,
    build_run_page_url,
    clamp_limit,
    enum_value,
    format_epoch_ms,
    more_results_line,
    run_failure_fields,
    run_lifecycle_fields,
    strip_ansi,
    take_page,
    truncate_ends,
    truncate_sql,
)

# jobs.list_runs rejects a page size above 25 ("it has to be no more than 26" on the wire).
_RUNS_PAGE_SIZE = 25


def _summarize_task(task: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "task_key": task.task_key,
        "depends_on": [dep.task_key for dep in (task.depends_on or []) if getattr(dep, "task_key", None)],
    }
    if task.existing_cluster_id:
        summary["existing_cluster_id"] = task.existing_cluster_id
    if task.job_cluster_key:
        summary["job_cluster_key"] = task.job_cluster_key
    notebook = task.notebook_task
    if notebook is not None:
        summary["notebook_path"] = notebook.notebook_path
    sql_task = task.sql_task
    if sql_task is not None:
        summary["warehouse_id"] = getattr(sql_task, "warehouse_id", None)
        query = getattr(sql_task, "query", None)
        if query is not None:
            summary["sql_query_snippet"] = truncate_sql(getattr(query, "query", "") or "")
    pipeline = task.pipeline_task
    if pipeline is not None:
        summary["pipeline_id"] = pipeline.pipeline_id
    return summary


def _summarize_job_cluster(job_cluster: Any) -> dict[str, Any]:
    spec = job_cluster.new_cluster
    autoscale = getattr(spec, "autoscale", None)
    return {
        "key": job_cluster.job_cluster_key,
        "spark_version": getattr(spec, "spark_version", None),
        "node_type_id": getattr(spec, "node_type_id", None),
        "workers": f"{autoscale.min_workers}–{autoscale.max_workers}"
        if autoscale
        else getattr(spec, "num_workers", None),
    }


def _schedule_dict(job: Any) -> dict[str, Any] | None:
    schedule = getattr(job, "schedule", None)
    if schedule is None:
        return None
    return {
        "quartz_cron_expression": schedule.quartz_cron_expression,
        "timezone_id": schedule.timezone_id,
        "pause_status": enum_value(schedule.pause_status),
    }


def get_job_info(job_id: str | int, credentials: dict[str, str] | None = None) -> dict[str, Any]:
    client = get_databricks_client(credentials)
    host = get_databricks_host(credentials)
    job = call_databricks(f"jobs.get({job_id})", lambda: client.jobs.get(job_id=int(job_id)))
    settings = job.settings
    if settings is None:
        raise ValueError(f"Job {job_id} has no settings.")
    tags = settings.tags or {}
    run_as = settings.run_as
    return {
        "job_id": job.job_id,
        "name": settings.name,
        "description": settings.description,
        "creator_user_name": job.creator_user_name,
        "created_time": job.created_time,
        "run_as": (getattr(run_as, "user_name", None) or getattr(run_as, "service_principal_name", None))
        if run_as
        else None,
        "parameters": {p.name: p.default for p in (settings.parameters or []) if getattr(p, "name", None)},
        "job_clusters": [_summarize_job_cluster(c) for c in (settings.job_clusters or [])],
        "schedule": _schedule_dict(settings),
        "max_concurrent_runs": settings.max_concurrent_runs,
        "tags": dict(tags),
        "tasks": [_summarize_task(task) for task in (settings.tasks or [])],
        "job_page_url": build_job_page_url(host, job.job_id),
    }


def format_job_markdown(info: dict[str, Any]) -> str:
    lines = [
        f"# Job: {info.get('name') or info.get('job_id')}",
        "",
        f"- **Job ID**: {info.get('job_id')}",
        f"- **URL**: {info.get('job_page_url')}",
    ]
    if info.get("description"):
        lines.append(f"- **Description**: {info['description']}")
    if info.get("run_as"):
        lines.append(f"- **Runs as**: {info['run_as']}")
    if info.get("creator_user_name"):
        lines.append(f"- **Creator**: {info['creator_user_name']}")
    if info.get("parameters"):
        lines.append("- **Parameters**: " + ", ".join(f"{k}={v!r}" for k, v in info["parameters"].items()))
    schedule = info.get("schedule")
    if schedule:
        lines.append(f"- **Schedule**: {schedule.get('quartz_cron_expression')} ({schedule.get('timezone_id')})")
    if info.get("max_concurrent_runs") is not None:
        lines.append(f"- **Max concurrent runs**: {info['max_concurrent_runs']}")
    job_clusters = info.get("job_clusters") or []
    if job_clusters:
        lines.extend(["", "## Job clusters"])
        for cluster in job_clusters:
            lines.append(
                f"- **{cluster['key']}**: {cluster['spark_version']}, {cluster['node_type_id']}, "
                f"workers={cluster['workers']}"
            )
    tasks = info.get("tasks") or []
    if tasks:
        lines.append("")
        lines.append("## Tasks")
        for task in tasks:
            lines.append(f"### {task.get('task_key')}")
            if task.get("depends_on"):
                lines.append(f"- **Depends on**: {', '.join(task['depends_on'])}")
            if task.get("notebook_path"):
                lines.append(f"- **Notebook**: `{task['notebook_path']}`")
            if task.get("sql_query_snippet"):
                lines.append(f"- **SQL**: `{task['sql_query_snippet']}`")
            if task.get("warehouse_id"):
                lines.append(f"- **Warehouse**: {task['warehouse_id']}")
            if task.get("pipeline_id"):
                lines.append(f"- **Pipeline**: {task['pipeline_id']}")
            if task.get("existing_cluster_id"):
                lines.append(f"- **Cluster**: {task['existing_cluster_id']}")
            if task.get("job_cluster_key"):
                lines.append(f"- **Job cluster key**: {task['job_cluster_key']}")
            lines.append("")
    return "\n".join(lines).rstrip()


def _run_task_cluster_id(task: Any) -> str | None:
    cluster_instance = getattr(task, "cluster_instance", None)
    if cluster_instance is not None:
        cluster_id = getattr(cluster_instance, "cluster_id", None)
        if cluster_id:
            return str(cluster_id)
    existing = getattr(task, "existing_cluster_id", None)
    if existing:
        return str(existing)
    return None


def _summarize_run_task(task: Any) -> dict[str, Any]:
    lifecycle = run_lifecycle_fields(task)
    summary: dict[str, Any] = {
        "task_key": task.task_key,
        "run_id": task.run_id,
        **lifecycle,
        **run_failure_fields(task),
    }
    cluster_id = _run_task_cluster_id(task)
    if cluster_id:
        summary["cluster_id"] = cluster_id
    pipeline_id = getattr(getattr(task, "pipeline_task", None), "pipeline_id", None)
    if pipeline_id:
        summary["pipeline_id"] = pipeline_id
    return summary


def get_run_info(run_id: str | int, credentials: dict[str, str] | None = None) -> dict[str, Any]:
    client = get_databricks_client(credentials)
    host = get_databricks_host(credentials)
    run = call_databricks(f"jobs.get_run({run_id})", lambda: client.jobs.get_run(run_id=int(run_id)))
    job_id = run.job_id
    run_page_url_raw = getattr(run, "run_page_url", None)
    run_page_url = (
        run_page_url_raw
        if isinstance(run_page_url_raw, str) and run_page_url_raw.strip()
        else (build_run_page_url(host, job_id, run.run_id) if job_id is not None else None)
    )
    lifecycle = run_lifecycle_fields(run)
    return {
        "run_id": run.run_id,
        "job_id": job_id,
        "run_name": run.run_name,
        **lifecycle,
        **run_failure_fields(run),
        "start_time": run.start_time,
        "end_time": run.end_time,
        "run_page_url": run_page_url,
        "tasks": [_summarize_run_task(task) for task in (run.tasks or [])],
    }


def format_run_markdown(info: dict[str, Any]) -> str:
    lines = [
        f"# Run: {info.get('run_name') or info.get('run_id')}",
        "",
        f"- **Run ID**: {info.get('run_id')}",
        f"- **Job ID**: {info.get('job_id')}",
        f"- **State**: {info.get('state')}",
        f"- **Result**: {info.get('result_state')}",
    ]
    if info.get("message"):
        code = f" ({info['termination_code']})" if info.get("termination_code") else ""
        lines.append(f"- **Why**: {info['message']}{code}")
    if info.get("run_page_url"):
        lines.append(f"- **URL**: {info['run_page_url']}")
    if start := format_epoch_ms(info.get("start_time")):
        lines.append(f"- **Start**: {start}")
    if end := format_epoch_ms(info.get("end_time")):
        lines.append(f"- **End**: {end}")
    tasks = info.get("tasks") or []
    if tasks:
        lines.append("")
        lines.append("## Tasks")
        cluster_ids = [str(task["cluster_id"]) for task in tasks if task.get("cluster_id")]
        if cluster_ids:
            unique = list(dict.fromkeys(cluster_ids))
            lines.append(f"- **Cluster ID(s)**: {', '.join(unique)}")
            lines.append("")
        for task in tasks:
            line = (
                f"- **{task.get('task_key')}**: state={task.get('state')}, "
                f"result={task.get('result_state')}, lifecycle={task.get('life_cycle_state')}"
            )
            if task.get("cluster_id"):
                line += f", cluster={task['cluster_id']}"
            if task.get("pipeline_id"):
                line += f", pipeline={task['pipeline_id']}"
            if task.get("message"):
                line += f" — {task['message']}"
            lines.append(line)
    return "\n".join(lines)


def list_job_runs(
    job_id: str | int | None = None,
    *,
    limit: int = 20,
    active_only: bool = False,
    completed_only: bool = False,
    start_time_from: int | None = None,
    start_time_to: int | None = None,
    credentials: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Recent runs, newest first, and whether more exist. ``job_id=None`` spans all jobs (per the Jobs API)."""
    client = get_databricks_client(credentials)
    host = get_databricks_host(credentials)
    cap = clamp_limit(limit, default=20, maximum=100)

    def _fetch_runs() -> tuple[list[Any], bool]:
        # The SDK iterator pages through every run of the job; stop at the cap instead.
        return take_page(
            client.jobs.list_runs(
                job_id=int(job_id) if job_id is not None else None,
                limit=min(cap + 1, _RUNS_PAGE_SIZE),
                active_only=active_only,
                completed_only=completed_only,
                start_time_from=start_time_from,
                start_time_to=start_time_to,
            ),
            cap,
        )

    raw_runs, more = call_databricks(f"jobs.list_runs({job_id if job_id is not None else 'all jobs'})", _fetch_runs)
    runs: list[dict[str, Any]] = []
    for run in raw_runs:
        lifecycle = run_lifecycle_fields(run)
        # When job_id is omitted, runs span multiple jobs -- use each run's own job_id
        # (present on BaseRun) rather than the (absent) input job_id for URL building.
        run_job_id = job_id if job_id is not None else getattr(run, "job_id", None)
        runs.append(
            {
                "run_id": run.run_id,
                "job_id": run_job_id,
                **lifecycle,
                **run_failure_fields(run),
                "start_time": run.start_time,
                "run_page_url": (
                    rp
                    if isinstance(rp := getattr(run, "run_page_url", None), str) and rp.strip()
                    else (build_run_page_url(host, run_job_id, run.run_id) if run_job_id is not None else None)
                ),
            }
        )
    return runs, more


def format_job_runs_markdown(runs: list[dict[str, Any]], *, job_id: str | int | None = None, more: bool = False) -> str:
    if not runs:
        return f"No runs found for job {job_id}." if job_id is not None else "No runs found."
    title = f"# Recent runs for job {job_id}" if job_id is not None else "# Recent runs (all jobs)"
    lines = [title, ""]
    for run in runs:
        job_prefix = "" if job_id is not None else f"Job {run.get('job_id')}, "
        lines.append(
            f"- {job_prefix}**Run {run.get('run_id')}**: state={run.get('state')}, "
            f"result={run.get('result_state')}, start={format_epoch_ms(run.get('start_time'))}"
        )
        if run.get("message"):
            lines.append(f"  - {run['message']}")
        if run.get("run_page_url"):
            lines.append(f"  - {run['run_page_url']}")
    text = "\n".join(lines)
    return text + more_results_line(len(runs), narrow_with="a job id or active_only") if more else text


def fetch_job_markdown(job_id: str | int, credentials: dict[str, str] | None = None) -> str:
    """Get job definition; returns markdown (single choke point for tools and retrievers)."""
    return format_job_markdown(get_job_info(job_id, credentials))


def fetch_run_markdown(run_id: str | int, credentials: dict[str, str] | None = None) -> str:
    """Get job run status; returns markdown (single choke point for tools and retrievers)."""
    return format_run_markdown(get_run_info(run_id, credentials))


def resolve_task_run_id(
    run_id: str | int,
    *,
    task_key: str | None = None,
    credentials: dict[str, str] | None = None,
) -> tuple[int, str | None]:
    """Resolve the task run ID required by ``jobs.get_run_output``."""
    client = get_databricks_client(credentials)
    run = call_databricks(f"jobs.get_run({run_id})", lambda: client.jobs.get_run(run_id=int(run_id)))
    tasks = run.tasks or []
    if not tasks:
        return int(run_id), None

    if task_key and task_key.strip():
        key = task_key.strip()
        for task in tasks:
            if task.task_key == key:
                return int(task.run_id), task.task_key
        available = [t.task_key for t in tasks if t.task_key]
        raise ValueError(f"task_key {key!r} not found; available: {', '.join(available) or '(none)'}")

    if len(tasks) == 1:
        return int(tasks[0].run_id), tasks[0].task_key

    parent_run_id = int(run_id)
    for task in tasks:
        if int(task.run_id) == parent_run_id:
            return parent_run_id, task.task_key

    task_refs = [f"{t.task_key} (run_id={t.run_id})" for t in tasks if t.task_key]
    raise ValueError(f"Multi-task run {run_id}: pass task_key. Tasks: {'; '.join(task_refs)}")


def _normalize_run_output(
    output: Any,
    *,
    task_run_id: int,
    task_key: str | None,
) -> dict[str, Any]:
    notebook = getattr(output, "notebook_output", None)
    notebook_result = getattr(notebook, "result", None) if notebook is not None else None
    notebook_truncated = getattr(notebook, "truncated", None) if notebook is not None else None

    sql = getattr(output, "sql_output", None)
    sql_summary: dict[str, Any] | None = None
    if sql is not None:
        sql_summary = {
            "warehouse_id": getattr(sql, "warehouse_id", None),
            "query_id": getattr(sql, "query_id", None),
            "status": enum_value(getattr(sql, "status", None)),
        }

    return {
        "task_run_id": task_run_id,
        "task_key": task_key,
        "child_run_id": getattr(getattr(output, "run_job_output", None), "run_id", None),
        "logs": getattr(output, "logs", None),
        "logs_truncated": getattr(output, "logs_truncated", None),
        "error": getattr(output, "error", None),
        "error_trace": getattr(output, "error_trace", None),
        "info": getattr(output, "info", None),
        "notebook_result": notebook_result,
        "notebook_result_truncated": notebook_truncated,
        "sql_output": sql_summary,
    }


def get_run_output_info(
    run_id: str | int,
    *,
    task_key: str | None = None,
    credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch notebook/SQL task stdout, errors, and structured output for a run."""
    task_run_id, resolved_task_key = resolve_task_run_id(run_id, task_key=task_key, credentials=credentials)
    client = get_databricks_client(credentials)
    output = call_databricks(
        f"jobs.get_run_output({task_run_id})",
        lambda: client.jobs.get_run_output(run_id=task_run_id),
    )
    return _normalize_run_output(output, task_run_id=task_run_id, task_key=resolved_task_key)


def format_run_output_markdown(info: dict[str, Any]) -> str:
    lines = [f"# Run output: {info.get('task_run_id')}", ""]
    if info.get("task_key"):
        lines.append(f"- **Task**: {info['task_key']}")
    if info.get("child_run_id"):
        lines.append(
            f"- **Child run**: {info['child_run_id']} (this task started another job; read it with databricks_run_get)"
        )
    if info.get("logs_truncated"):
        lines.append("- **Logs truncated (API)**: yes, the API keeps only the last 5 MB")
    if info.get("notebook_result_truncated"):
        lines.append("- **Notebook result truncated (API)**: yes")

    if info.get("error"):
        lines.extend(["", "## Error", "", strip_ansi(str(info["error"]))])
    if info.get("error_trace"):
        lines.extend(
            [
                "",
                "## Error trace",
                "",
                "```",
                truncate_ends(strip_ansi(str(info["error_trace"])), max_chars=8000, head_chars=1500),
                "```",
            ]
        )
    if info.get("info"):
        lines.extend(["", "## Info", "", str(info["info"])])

    sql = info.get("sql_output")
    if sql and any(sql.values()):
        lines.extend(["", "## SQL output", ""])
        if sql.get("warehouse_id"):
            lines.append(f"- **Warehouse**: {sql['warehouse_id']}")
        if sql.get("query_id"):
            lines.append(f"- **Query ID**: {sql['query_id']}")
        if sql.get("status"):
            lines.append(f"- **Status**: {sql['status']}")

    if info.get("notebook_result"):
        lines.extend(
            [
                "",
                "## Notebook result",
                "",
                "```",
                truncate_ends(str(info["notebook_result"]), max_chars=4000, head_chars=1500),
                "```",
            ]
        )

    logs = info.get("logs")
    if logs:
        lines.extend(
            ["", "## Logs", "", "```", truncate_ends(strip_ansi(str(logs)), max_chars=20_000, head_chars=2000), "```"]
        )
    elif not info.get("error") and not info.get("notebook_result"):
        lines.extend(
            [
                "",
                "_No logs or structured output returned for this task. The API has no logs for notebook, pipeline "
                "or spark-submit tasks; for a pipeline task read its events with databricks_pipeline_events_list._",
            ]
        )

    return "\n".join(lines).rstrip()


def fetch_run_output_markdown(
    run_id: str | int,
    *,
    task_key: str | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """Get job run task output; returns markdown (single choke point for tools and retrievers)."""
    return format_run_output_markdown(get_run_output_info(run_id, task_key=task_key, credentials=credentials))


def fetch_job_runs_markdown(
    job_id: str | int | None = None,
    *,
    limit: int = 20,
    active_only: bool = False,
    completed_only: bool = False,
    start_time_from: int | None = None,
    start_time_to: int | None = None,
    credentials: dict[str, str] | None = None,
) -> str:
    """List recent job runs; returns markdown (single choke point for tools and retrievers)."""
    runs, more = list_job_runs(
        job_id,
        limit=limit,
        active_only=active_only,
        completed_only=completed_only,
        start_time_from=start_time_from,
        start_time_to=start_time_to,
        credentials=credentials,
    )
    return format_job_runs_markdown(runs, job_id=job_id, more=more)


def cancel_run(run_id: str | int, credentials: dict[str, str] | None = None) -> str:
    """Cancel an active job run."""
    client = get_databricks_client(credentials)
    call_databricks(f"jobs.cancel_run({run_id})", lambda: client.jobs.cancel_run(run_id=int(run_id)))
    return f"Cancel requested for run `{run_id}`."


def run_job_now(job_id: str | int, credentials: dict[str, str] | None = None) -> str:
    """Trigger a job run immediately."""
    client = get_databricks_client(credentials)

    def _run() -> Any:
        return client.jobs.run_now(job_id=int(job_id))

    result = call_databricks(f"jobs.run_now({job_id})", _run)
    run_id = getattr(result, "run_id", None)
    if run_id is not None:
        return f"Job `{job_id}` triggered; run_id={run_id}."
    return f"Job `{job_id}` triggered."
