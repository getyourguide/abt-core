"""Generic read-only Datadog tool: ``datadog_read`` covers every pup command the curated tools do not."""

from __future__ import annotations

from langchain_core.tools import tool

from ._exec import run_pup


@tool(parse_docstring=True)
def datadog_read(domain: str, command: str = "", arguments: list[str] | None = None) -> str:
    """Run any read-only Datadog command through the pup CLI: the fallback for what the dedicated datadog_* tools do not cover.

    Prefer datadog_logs_search, datadog_logs_aggregate, datadog_metrics_query, datadog_monitors_search,
    datadog_traces_search and datadog_incidents_list for their jobs. Use this for everything else:
    reading one monitor, dashboard, SLO, host, trace or incident by id, listing SLOs or dashboards,
    events, RUM, error tracking, database monitoring, synthetics, notebooks, and the other 80+ domains.
    You do not need to know the flags in advance: call it with only a domain to get that domain's
    commands, and a wrong command or flag is rejected with the commands or flags that exist. The result
    is JSON with the payload under data and paging under metadata; when metadata.truncated is true,
    follow metadata.next_action or narrow the request. APM durations are in NANOSECONDS. Commands that
    read or write local files (--file, --output-file) and domains for credentials, local execution or raw
    HTTP are not available.

    Args:
        domain: A Datadog domain such as 'monitors', 'dashboards', 'slos', 'infrastructure', 'events', 'rum'.
        command: Space-separated subcommand path inside the domain, e.g. 'get' or 'hosts list'. Empty lists the domain's commands.
        arguments: Positional values and flags, one token each, flags as '--name=value'.
            Examples: ['12345678'] for 'monitors get'; ['--query=env:prod', '--limit=20'].
    """
    return run_pup(domain, command, arguments or [], write=False)


__all__ = ["datadog_read"]
