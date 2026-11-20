"""Runtime bridge for loom ``mode: remote`` agents.

A remote upstream agent is exposed to the calling LLM through the *same*
delegation mechanism as a local subagent (deepagents ``CompiledSubAgent``), but
its ``runnable`` calls the producer's ``abt watch consume --serve-api`` HTTP API instead
of running the agent locally. The submit-and-poll loop lives here, so the parent
LLM sees one ordinary synchronous delegation call.

Wire protocol (matches :mod:`abt.watch.http_app`):
    POST {endpoint}/api/agents/{name}/invoke  -> 202 {run_id, status_url}
    GET  {status_url}                         -> {status, output, error, ...}
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any
from urllib.parse import urljoin

import httpx
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from abt.infra.http_redirect import same_origin
from abt.integrations._resilience import with_retry_async
from abt.log import get_logger
from abt.loom.invoke_protocol import STATUS_SUCCEEDED, TERMINAL_STATUSES, cancel_path, invoke_path
from abt.runtime.agent_spec import LoomRemoteSpec

logger = get_logger(__name__)

_POLL_INTERVAL_S = 2.0
# Default ceiling for a single remote call (submit + poll) when the loom entry sets
# no ``timeout_seconds``. The producer also enforces its own run cap; this just stops
# a wedged poll loop from hanging the parent agent forever.
_DEFAULT_DEADLINE_S = 600.0
_MAX_HTTP_ATTEMPTS = 3
# Bound on the courtesy cancel sent when the caller gives up: it must not hold up a caller that is itself being stopped.
_CANCEL_TIMEOUT_S = 5.0


def _last_message_text(state: Any) -> str:
    """Extract the task text the parent handed this subagent."""
    messages = state.get("messages", []) if isinstance(state, dict) else []
    if not messages:
        return ""
    last = messages[-1]
    content = getattr(last, "content", last)
    if isinstance(content, str):
        return content
    # Content blocks (list of dicts) — concatenate any text parts.
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content)


def _is_retryable_status(resp: httpx.Response) -> bool:
    return resp.status_code == 429 or resp.status_code >= 500


class _RetryableResponse(Exception):
    """Wraps a transient (429/5xx) HTTP response so it can flow through the
    shared exception-based retry helper instead of a hand-rolled result-retry loop."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response


def _is_retryable_exception(exc: Exception) -> bool:
    return isinstance(exc, (httpx.TransportError, httpx.TimeoutException, _RetryableResponse))


async def _request_with_retry(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
    """One HTTP request with bounded retry on transient failures (5xx/429/network)."""

    async def _do() -> httpx.Response:
        resp = await client.request(method, url, **kwargs)
        if _is_retryable_status(resp):
            raise _RetryableResponse(resp)
        return resp

    try:
        return await with_retry_async(
            _do, attempts=_MAX_HTTP_ATTEMPTS, base_delay_seconds=2.0, retry_on=_is_retryable_exception
        )
    except _RetryableResponse as exc:
        # Retries exhausted but the producer kept responding (just with a bad
        # status) — return that last response so callers see the real status
        # code/body instead of a generic retry-exhaustion error.
        return exc.response


async def _cancel_remote_run(client: httpx.AsyncClient, url: str) -> None:
    """Best-effort cancel of a run this caller no longer waits for, so it stops spending on the producer.

    One attempt, no retry: the producer's own ``--invoke-max-run-seconds`` ceiling is the backstop."""
    try:
        async with asyncio.timeout(_CANCEL_TIMEOUT_S):
            resp = await client.post(url)
    except Exception:
        logger.warning("Loom remote call: could not cancel the abandoned run at %s", url, exc_info=True)
        return
    if resp.is_success:
        logger.info("Loom remote call: cancelled the abandoned run at %s (HTTP %d)", url, resp.status_code)
    else:
        # 404/405 is a producer that predates cancel, 401 a rotated token: the run goes on until the producer's ceiling.
        logger.warning(
            "Loom remote call: the producer refused to cancel the abandoned run at %s (HTTP %d); it keeps running "
            "until the producer's --invoke-max-run-seconds",
            url,
            resp.status_code,
        )


def _join_same_origin(invoke_url: str, ref: str) -> str:
    """Resolve *ref*, a URL the producer sent back, against *invoke_url*; refuse another origin.

    The client sends the bearer token on every request, so a producer that answers with an absolute ``status_url``
    on a different host would receive it.
    """
    url = urljoin(invoke_url, ref)
    if not same_origin(invoke_url, url):
        raise ValueError(f"the producer returned {ref!r}, which is not on the invoke URL's origin; not following it")
    return url


def build_remote_subagent_runnable(spec: LoomRemoteSpec) -> RunnableLambda:
    """Build the ``runnable`` for a remote loom agent's ``CompiledSubAgent``."""
    invoke_url = f"{spec.endpoint}{invoke_path(spec.agent_name)}"
    deadline_s = spec.timeout_seconds if spec.timeout_seconds is not None else _DEFAULT_DEADLINE_S

    def _error(msg: str) -> dict[str, list[AIMessage]]:
        # Return the error as the subagent's answer so the parent LLM can react
        # (graceful degradation) instead of crashing the whole run.
        return {"messages": [AIMessage(content=f"[remote agent '{spec.agent_name}' error] {msg}")]}

    async def _run(state: Any) -> dict[str, list[AIMessage]]:
        # Token resolves at call time from the env var named in the manifest — never
        # stored in the compiled artifact. Fail fast with an actionable message
        # instead of sending an unauthenticated request and surfacing an opaque 401.
        headers: dict[str, str] = {}
        if spec.auth_token_env:
            token = os.environ.get(spec.auth_token_env)
            if not token:
                return _error(
                    f"env var ${{{spec.auth_token_env}}} is not set — export the producer's invoke token before running"
                )
            headers = {"Authorization": f"Bearer {token}"}
        text = _last_message_text(state)
        idem = uuid.uuid4().hex
        try:
            async with httpx.AsyncClient(timeout=30.0, headers=headers) as client:
                submit = await _request_with_retry(
                    client,
                    "POST",
                    invoke_url,
                    json={"input": text, "idempotency_key": idem},
                )
                if submit.status_code == 401:
                    hint = f" — check ${{{spec.auth_token_env}}}" if spec.auth_token_env else ""
                    return _error(f"authentication failed (401){hint}")
                if submit.status_code == 403:
                    # Producer uses 403 for access-denied (agent not public / unknown),
                    # NOT auth failure — surface its message so the caller sees the real cause.
                    return _error(f"access denied (403): {submit.text[:200]}")
                if submit.status_code == 404:
                    return _error(f"agent '{spec.agent_name}' not found or not public at {spec.endpoint}")
                if submit.status_code >= 400:
                    return _error(f"invoke failed: HTTP {submit.status_code} {submit.text[:200]}")

                body = submit.json()
                cancel_url = _join_same_origin(invoke_url, cancel_path(spec.agent_name, body["run_id"]))
                try:
                    status_url = _join_same_origin(invoke_url, body["status_url"])
                except (KeyError, ValueError):
                    # The run is already going on the producer: do not leave it spending.
                    await _cancel_remote_run(client, cancel_url)
                    raise
                loop = asyncio.get_running_loop()
                deadline = loop.time() + deadline_s
                settled = False
                try:
                    while True:
                        if loop.time() > deadline:
                            return _error(f"remote run exceeded {deadline_s:.0f}s deadline")
                        poll = await _request_with_retry(client, "GET", status_url)
                        if poll.status_code >= 400:
                            return _error(f"poll failed: HTTP {poll.status_code}")
                        run = poll.json()
                        status = run.get("status")
                        if status == STATUS_SUCCEEDED:
                            settled = True
                            return {"messages": [AIMessage(content=run.get("output") or "")]}
                        # Every final status other than ``succeeded`` (``failed``, ``cancelled``) is a failed call.
                        if status in TERMINAL_STATUSES:
                            settled = True
                            return _error(run.get("error") or f"remote agent run {status}")
                        await asyncio.sleep(_POLL_INTERVAL_S)
                finally:
                    # Deadline, a poll error, or this call being cancelled (the parent run was stopped): the remote
                    # run is no longer wanted by anyone.
                    if not settled:
                        await _cancel_remote_run(client, cancel_url)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("Loom remote call to %s failed: %s", invoke_url, exc)
            return _error(f"remote call error: {type(exc).__name__}: {exc}")

    return RunnableLambda(_run, name=f"remote:{spec.agent_name}")
