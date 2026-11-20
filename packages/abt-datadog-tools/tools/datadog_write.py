"""Mutating Datadog tool: ``datadog_write`` (write-gated via abt_package.yaml)."""

from __future__ import annotations

from langchain_core.tools import tool

from ._exec import run_pup


@tool(parse_docstring=True)
def datadog_write(domain: str, command: str = "", arguments: list[str] | None = None) -> str:
    """Run a state-changing Datadog command through the pup CLI: mute, create, update or delete monitors, downtimes, incidents and more.

    This changes the live Datadog organization and requires allow_writes. Confirmation prompts are
    auto-approved because the agent runs unattended, so check domain, command and arguments before you
    call, read the current state first with datadog_read, and treat delete commands as irreversible.
    Call it with only a domain to get that domain's write commands; a wrong command or flag is rejected
    with the ones that exist. Read-only commands are rejected here: use datadog_read for them. Create
    and update commands take their body from a JSON file with --file=<path>. Domains for credentials,
    local execution or raw HTTP are not available.

    Args:
        domain: A Datadog domain such as 'monitors', 'downtime', 'incidents', 'slos'.
        command: Space-separated subcommand path inside the domain, e.g. 'delete' or 'update'. Empty lists the domain's write commands.
        arguments: Positional values and flags, one token each, flags as '--name=value'.
            Examples: ['12345678'] to delete monitor 12345678; ['12345678', '--file=/path/monitor.json'] to update it.
    """
    return run_pup(domain, command, arguments or [], write=True)


__all__ = ["datadog_write"]
