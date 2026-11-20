"""Wire contract for the loom remote-agent invoke API.

Single source of truth shared by the **producer** (:mod:`abt.watch.http_app`) and
the **consumer** (:mod:`abt.loom.remote_tool`), so the HTTP contract cannot drift
between the two sides. Both import path templates and status constants from here.

    POST  {INVOKE_PATH}   {input, idempotency_key?}  -> 202 {run_id, status_url}
    GET   {RUN_PATH}                                 -> {status, output, error, ...}
    POST  {CANCEL_PATH}                              -> 200 {run_id, status} | 202 {run_id, status: "running"}
    GET   {HEALTH_PATH}                              -> watch health payload
"""

from __future__ import annotations

# Path templates use Starlette's ``{param}`` syntax so they double as route patterns.
INVOKE_PATH = "/api/agents/{name}/invoke"
RUN_PATH = "/api/agents/{name}/runs/{run_id}"
CANCEL_PATH = "/api/agents/{name}/runs/{run_id}/cancel"
HEALTH_PATH = "/health"

# Run lifecycle states returned by the poll endpoint.
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
TERMINAL_STATUSES = frozenset({STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED})


def invoke_path(name: str) -> str:
    """Concrete invoke path for *name* (no leading host)."""
    return INVOKE_PATH.format(name=name)


def run_path(name: str, run_id: str) -> str:
    """Concrete poll path for a run."""
    return RUN_PATH.format(name=name, run_id=run_id)


def cancel_path(name: str, run_id: str) -> str:
    """Concrete cancel path for a run."""
    return CANCEL_PATH.format(name=name, run_id=run_id)
