"""Curated read-only Datadog tools: typed parameters over the shared ``run_pup`` choke point.

Each tool covers one investigation step the generic ``datadog_read`` handles poorly: the model
gets named, typed parameters (no flag strings to guess) and a description written for that step.
Everything still passes through the same spec validation, ``--read-only`` pin and error handling.
"""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import tool

from ._exec import run_pup


def _flags(**values: object) -> list[str]:
    """``--flag=value`` tokens for every set value; one token per flag keeps values starting with ``-`` safe."""
    return [f"--{name.replace('_', '-')}={value}" for name, value in values.items() if value not in (None, "")]


def _blank(name: str, value: str, hint: str) -> str | None:
    """An empty value would be dropped from the flags and surface as a bare pup usage error."""
    return None if value.strip() else f"[ERROR] {name} must not be empty. {hint}"


def _out_of_range(name: str, value: int, low: int, high: int) -> str | None:
    if low <= value <= high:
        return None
    return f"[ERROR] {name} must be between {low} and {high}, got {value}."


@tool(parse_docstring=True)
def datadog_logs_search(
    query: str,
    start: str = "1h",
    end: str = "now",
    limit: int = 10,
    sort: Literal["desc", "asc"] = "desc",
    storage: Literal["auto", "indexes", "online-archives", "flex"] = "auto",
    cursor: str = "",
) -> str:
    """Fetch individual Datadog log events that match a query, newest first.

    Use this when you need the actual log messages and attributes, for example to read an error's
    stack trace or find which request failed. To count logs or see how they distribute over a field
    (per service, per status, per minute), use datadog_logs_aggregate instead of fetching events and
    counting them yourself. Start with a narrow query and a short time range: each event can be
    large, and a wide search fills your context quickly. The result is JSON with the events under
    data and paging information under metadata; when metadata.truncated is true, pass
    metadata.next_cursor as cursor to read the next page.

    Args:
        query: Datadog log search query, e.g. 'service:checkout status:error', '@http.status_code:>=500',
            '"connection reset"' (exact phrase), '-status:info' (negation), 'host:i-*' (wildcard). Use '*' for everything.
        start: Start of the time range: relative ('15m', '1h', '7d'), 'now', an RFC3339 timestamp, or Unix time.
        end: End of the time range, same formats as start.
        limit: Maximum events to return, 1-100. Each event is about 3 KB, so keep it at 10-20 and page for more.
        sort: 'desc' for newest first, 'asc' for oldest first.
        storage: Which storage tier to search. Searches reaching far back may need 'flex' or 'online-archives'.
        cursor: Paging cursor: the metadata.next_cursor value from a previous result. Leave empty for the first page.
    """
    if err := _blank("query", query, "Use '*' to match every log.") or _out_of_range("limit", limit, 1, 100):
        return err
    flags = _flags(query=query, **{"from": start}, to=end, limit=limit, sort=sort, storage=storage, cursor=cursor)
    return run_pup("logs", "search", flags, write=False)


@tool(parse_docstring=True)
def datadog_logs_aggregate(
    query: str,
    compute: str = "count",
    group_by: str = "",
    start: str = "1h",
    end: str = "now",
    limit: int = 10,
    interval: str = "",
) -> str:
    """Count or aggregate Datadog logs server-side, optionally grouped by fields or bucketed over time.

    Use this to answer 'how many', 'which services', 'is it getting worse' questions: it returns a
    few numbers instead of thousands of events, so it is the first step of almost every log
    investigation. Follow up with datadog_logs_search on the group that stands out to read example
    events. Example: query 'status:error', compute 'count', group_by 'service' returns the error count
    per service. Add interval to get a timeseries instead of totals.

    Args:
        query: Datadog log search query, e.g. 'service:checkout status:error'. Use '*' for all logs.
        compute: Comma-separated aggregations: 'count', 'avg(@duration)', 'sum(@bytes)', 'min(@x)', 'max(@x)',
            'percentile(@duration, 95)', 'cardinality(@usr.id)'.
        group_by: Comma-separated fields to group by, e.g. 'service' or 'service,status'. Empty for a single total.
        start: Start of the time range: relative ('15m', '1h', '7d'), 'now', an RFC3339 timestamp, or Unix time.
        end: End of the time range, same formats as start.
        limit: Maximum groups per field, 1-100.
        interval: Bucket size such as '1m', '5m' or '1h'; when set, the result is a timeseries. Empty for totals.
    """
    if err := _blank("query", query, "Use '*' to match every log.") or _out_of_range("limit", limit, 1, 100):
        return err
    flags = _flags(
        query=query, compute=compute, group_by=group_by, **{"from": start}, to=end, limit=limit, interval=interval
    )
    return run_pup("logs", "aggregate", flags, write=False)


@tool(parse_docstring=True)
def datadog_metrics_query(query: str, start: str = "1h", end: str = "now") -> str:
    """Query Datadog metric timeseries and return the values over time.

    Use this to see how a metric behaved: CPU, latency, error rate, queue depth. The query needs an
    aggregation, a metric name, an optional scope in braces and an optional grouping, for example
    'avg:system.cpu.user{env:prod} by {host}'. If you do not know the metric name, find it first with
    datadog_read (domain 'metrics', command 'search' or 'list'). Points come at the metric's native
    resolution (often 10 seconds), so for anything beyond a few minutes append a rollup such as
    '.rollup(avg, 300)' to get one point per 5 minutes instead of hundreds. Keep the time range as short
    as the question allows; long ranges are slow.

    Args:
        query: '<aggregation>:<metric>{<scope>} by {<group>}', where the aggregation is avg, sum, min, max or count,
            optionally followed by '.rollup(avg, 300)'. Example: 'sum:trace.http.request.errors{service:checkout} by {resource_name}'.
        start: Start of the time range: relative ('15m', '1h', '7d'), 'now', or Unix time.
        end: End of the time range: 'now' or Unix time.
    """
    if err := _blank("query", query, "Example: 'avg:system.cpu.user{*}'."):
        return err
    return run_pup("metrics", "query", _flags(query=query, **{"from": start}, to=end), write=False)


@tool(parse_docstring=True)
def datadog_monitors_search(query: str = "", page: int = 0, per_page: int = 10) -> str:
    """Search Datadog monitors by text, status or tag, to find which monitors exist or are alerting.

    Use this to answer 'what is alerting', 'which monitors cover service X' or to find a monitor's
    id. Each result carries the monitor id; read one monitor's full definition with datadog_read
    (domain 'monitors', command 'get', arguments ['<id>']). To filter by exact name or tag list instead,
    use datadog_read with 'monitors list' and its --name or --tags flags. Results are paged.

    Args:
        query: Free text plus filters, e.g. 'status:Alert', 'tag:team:payments', 'checkout latency'. Empty lists all monitors.
        page: Zero-based page number.
        per_page: Results per page, 1-50.
    """
    if err := _out_of_range("per_page", per_page, 1, 50):
        return err
    flags = _flags(query=query, page=page, per_page=per_page)
    # `counts` is org-wide facet totals (~50 KB on a large org) that no investigation step needs.
    return run_pup("monitors", "search", flags, write=False, jq="del(.counts)")


@tool(parse_docstring=True)
def datadog_traces_search(
    query: str = "*",
    start: str = "1h",
    end: str = "now",
    limit: int = 5,
    sort: Literal["-timestamp", "timestamp"] = "-timestamp",
    cursor: str = "",
) -> str:
    """Search Datadog APM spans, for example the slow or failing requests of one service.

    Use this to find individual traces behind a latency or error problem. Each result is a span with its
    service, resource, duration, status and trace id; read a whole trace with datadog_read (domain
    'traces', command 'get', arguments ['<trace_id>']). Durations are in NANOSECONDS: a duration of
    30649076 is 30.6 milliseconds and 1 second is 1000000000, so 'slower than 5s' is '@duration:>5000000000'. For counts or percentiles per service use
    datadog_read with 'traces aggregate' instead of fetching spans. When metadata.truncated is true, pass
    metadata.next_cursor as cursor for the next page.

    Args:
        query: Span query, e.g. 'service:checkout status:error', 'service:api resource_name:/cart @duration:>5000000000'.
            Defaults to '*' (all spans); always narrow by service.
        start: Start of the time range: relative ('15m', '1h', '7d'), 'now', an RFC3339 timestamp, or Unix time.
        end: End of the time range, same formats as start.
        limit: Maximum spans to return, 1-100. Each span is about 5 KB, so keep it at 5-10 and page for more.
        sort: '-timestamp' for newest first, 'timestamp' for oldest first.
        cursor: Paging cursor: the metadata.next_cursor value from a previous result. Leave empty for the first page.
    """
    if err := _out_of_range("limit", limit, 1, 100):
        return err
    flags = _flags(query=query, **{"from": start}, to=end, limit=limit, sort=sort, cursor=cursor)
    return run_pup("traces", "search", flags, write=False)


@tool(parse_docstring=True)
def datadog_incidents_list(query: str = "", limit: int = 50) -> str:
    """List Datadog incidents; with no query, only ACTIVE incidents are returned.

    Use this to see which incidents are open or to review past ones. Resolved incidents are hidden
    unless you ask for them: pass 'state:resolved' or 'state:(active OR stable OR resolved)'. Read one
    incident in full with datadog_read (domain 'incidents', command 'get', arguments ['<id>']).

    Args:
        query: Incident search, e.g. 'state:resolved', 'severity:SEV-2', 'state:(active OR stable)'. Empty means state:active.
        limit: Maximum incidents to return, 1-100.
    """
    if err := _out_of_range("limit", limit, 1, 100):
        return err
    return run_pup("incidents", "list", _flags(query=query, limit=limit), write=False)


__all__ = [
    "datadog_incidents_list",
    "datadog_logs_aggregate",
    "datadog_logs_search",
    "datadog_metrics_query",
    "datadog_monitors_search",
    "datadog_traces_search",
]
