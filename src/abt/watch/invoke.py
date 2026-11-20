"""Agent invocation for ``abt watch consume --serve-api``.

The HTTP side enqueues (:class:`QueueInvokeBackend`) and any worker executes (:func:`execute_invocation`),
with the run state in a :class:`~abt.watch.run_store.RunStore` so any replica can answer a poll.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from abt.commands.invocation_prep import reject_unresolved_workflow_refs
from abt.exceptions import AbtError
from abt.infra.redaction import redact_sensitive_text
from abt.log import get_logger
from abt.loom.invoke_protocol import STATUS_CANCELLED, STATUS_QUEUED, STATUS_RUNNING
from abt.runtime.effective_config import GuardrailContext, guardrail_context_scope
from abt.watch.dispatcher import RunDeferred, watch_metric
from abt.watch.invoke_config import DEFAULT_MAX_QUEUE_LAG, DEFAULT_MAX_RUN_SECONDS
from abt.watch.models import KIND_AGENT, DispatchRequest
from abt.watch.run_store import (
    LEASE_RENEW_SECONDS,
    Claim,
    IdempotencyConflict,
    RunStore,
    is_run_id,
)

if TYPE_CHECKING:
    from abt import AgentBuildTool
    from abt.artifacts import WritableManifest
    from abt.watch.runner import ProfileSelection

logger = get_logger(__name__)

#: Jinja checks of caller input that may run at once: each is CPU-bound, and a burst must not crowd out the event loop.
_PARSE_CONCURRENCY = 4
#: An idempotent retry republishes a run that was published but has sat ``queued`` this long: its entry was lost
#: (read by a worker that died before starting it, without ``--acks-late``). Generous, so pod clock skew cannot
#: trigger it.
REPUBLISH_AFTER_SECONDS = 15.0
#: At most one re-publish of a run that was never published (its publish failed, or its pod died mid-way) per
#: this long.
REPUBLISH_UNPUBLISHED_WINDOW_SECONDS = 2.0
#: At most one re-publish of a run per this long, however often its caller retries.
REPUBLISH_WINDOW_SECONDS = 30.0
#: Tries to record a run's outcome through a Redis outage before giving up and leaving the entry for redelivery:
#: 0.5s, 1s, 2s, 4s, 8s, then 10s between attempts (about 35s).
_FINISH_ATTEMPTS = 8
_FINISH_RETRY_DELAY_SECONDS = 0.5
_FINISH_RETRY_MAX_DELAY_SECONDS = 10.0
#: What a caller's var value may not contain: Jinja delimiters (it would be rendered again) and NUL.
_TEMPLATE_SYNTAX = re.compile(r"\{\{|\{%|\{#|\x00")
#: After a failed compile, requests fail fast for this long instead of each one re-running (and queueing behind) it.
_COMPILE_RETRY_SECONDS = 5.0
#: A compile is discarded and redone when the project root is repointed while it runs, since it may have read
#: two checkouts. After this many in a row the root is changing faster than the project compiles.
_COMPILE_ATTEMPTS = 3


class InvokeUnavailable(RuntimeError):
    """The invoke backend (Redis, or the project compile) is unavailable — the caller should retry."""


class RunTimedOut(Exception):
    """An invoked run hit the worker's wall-clock ceiling and was cancelled."""


class InvokeBusy(Exception):
    """The queue is too deep to take another run — the caller should back off."""


class InvokeBackend(Protocol):
    """What the HTTP layer needs from whatever runs the invoked agents."""

    async def submit(
        self,
        name: str,
        input_text: str,
        idempotency_key: str | None,
        *,
        template_vars: dict[str, str] | None = None,
    ) -> str | None:
        """Register a run and return its id; ``None`` for a private or unknown agent."""
        ...

    async def get(self, name: str, run_id: str) -> dict[str, Any] | None:
        """The poll payload for a run, or ``None`` when it is unknown (or belongs to another agent)."""
        ...

    async def cancel(self, name: str, run_id: str) -> str | None:
        """Stop a run: the status it is in afterwards (``cancelled``, or ``running`` while its worker is still being
        told to stop), or ``None`` when it is unknown (or belongs to another agent)."""
        ...


@dataclass(frozen=True, slots=True)
class InvokeOutcome:
    ok: bool
    output: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    error: str | None = None
    #: The run was stopped on request, not finished: it is recorded ``cancelled``, not ``failed``.
    cancelled: bool = False


_CANCELLED = InvokeOutcome(ok=False, error=STATUS_CANCELLED, cancelled=True)


class AgentInvoker:
    """Compiles the project on first use, recompiles it when the project root is repointed, and runs its public agents.

    Workers have no reconcile loop and no manifest preload; this is the opt-in exception for invoke requests.
    A deploy that swaps the checkout under a stable path (git-sync repoints a symlink to a fresh worktree) is
    picked up on the next request, with no restart. A run keeps the manifest it started on, and the previous
    manifest keeps serving while a new one compiles or if it fails to. An in-place edit of the checkout is not
    detected.
    """

    def __init__(
        self,
        project_root: Path,
        profile: ProfileSelection | None = None,
        *,
        max_run_seconds: float = DEFAULT_MAX_RUN_SECONDS,
    ) -> None:
        from abt.watch.runner import ProfileSelection

        self._project_root = project_root
        self._max_run_seconds = max_run_seconds
        # The worker's ``--target``/``--profiles-dir`` — or, with neither, the process-active profile, which
        # is all a deployment with an inline profile and no ``profiles.yaml`` on disk has.
        self._profile = profile or ProfileSelection()
        self._tool: AgentBuildTool | None = None
        self._manifest: WritableManifest | None = None
        self._lock = asyncio.Lock()
        self._compile_failure: tuple[float, Exception, Path] | None = None
        self._settable_vars: dict[str, frozenset[str]] = {}
        #: Where the project root pointed when the serving manifest's compile started: a later difference
        #: means a newer checkout is live.
        self._serving_target = self._root_target()
        #: Content digest of the serving checkout, for ``/ready`` and metrics.
        self._revision: str | None = None
        #: The newer checkout that failed to compile, with when and why: it is not retried for
        #: ``_COMPILE_RETRY_SECONDS``, and the older manifest keeps serving meanwhile.
        self._refresh_failure: tuple[Path, float, Exception] | None = None

    @property
    def ready(self) -> bool:
        """Whether the project has compiled — until it has, every invoke fails."""
        return self._tool is not None

    @property
    def revision(self) -> str | None:
        """Digest of the checkout the serving manifest was compiled from, ``None`` before the first compile."""
        return self._revision

    @property
    def refresh_error(self) -> str | None:
        """The exception class that stopped the live checkout compiling, or ``None`` when serving the live one.

        Only the class leaves this object: the message can echo a source line, and ``/ready`` and ``/health`` are
        unauthenticated. The full error is logged where the failure is caught.
        """
        failure = self._refresh_failure
        # A failure is about one checkout: once the root points elsewhere it no longer describes what is live.
        if failure is None or failure[0] != self._root_target():
            return None
        return type(failure[2]).__name__

    def _root_target(self) -> Path:
        return Path(os.path.realpath(self._project_root))

    async def ensure_ready(self) -> None:
        if self._tool is not None:
            await self._refresh_if_repointed()
            return
        async with self._lock:
            if self._tool is not None:
                return
            if self._compile_failure is not None:
                failed_at, error, failed_target = self._compile_failure
                # A deploy since the failure may have fixed it: only the checkout that failed is held off.
                if failed_target == self._root_target() and time.monotonic() - failed_at < _COMPILE_RETRY_SECONDS:
                    raise error
            try:
                await self._compile()
            except Exception as exc:
                self._compile_failure = (time.monotonic(), exc, self._root_target())
                raise
            self._compile_failure = None

    async def _compile(self) -> None:
        from abt import AgentBuildTool
        from abt.artifacts import compile_manifest
        from abt.artifacts.partial_parse import source_revision

        for _ in range(_COMPILE_ATTEMPTS):
            target = self._root_target()
            # Off the event loop: a compile must not stall /health or the other runs on this worker.
            manifest = await asyncio.to_thread(compile_manifest, self._project_root, live=False)
            tool = AgentBuildTool(
                self._project_root,
                manifest=manifest,
                publish_profile_env=self._profile.publish_env,
                **self._profile.runner_kwargs(),
            )
            # Hashed through the resolved target, not the link: it names the checkout this compile started on.
            revision = await asyncio.to_thread(source_revision, target)
            if self._root_target() == target:
                break
            logger.info("Invoke: the project root was repointed while compiling %s; compiling again", target.name)
        else:
            raise RuntimeError(f"the project root was repointed while compiling, {_COMPILE_ATTEMPTS} times in a row")
        previous = self._revision
        self._tool, self._manifest, self._revision, self._serving_target = tool, manifest, revision, target
        # Cached per agent name from the previous manifest's prompts.
        self._settable_vars = {}
        logger.info("Invoke: serving project revision %s", revision)
        if previous is not None and revision != previous:
            watch_metric("invoke_revision_changed", revision=revision, previous=previous)

    async def _refresh_if_repointed(self) -> None:
        target = self._root_target()
        if target == self._serving_target:
            # Pointed back at what is already served (a rollback): nothing is failing any more.
            self._refresh_failure = None
            return
        failure = self._refresh_failure
        if failure is not None and failure[0] == target and time.monotonic() - failure[1] < _COMPILE_RETRY_SECONDS:
            return
        # A compile is already underway for the first request to notice: the others keep serving the current one.
        if self._lock.locked():
            return
        async with self._lock:
            try:
                await self._compile()
            except Exception as exc:
                self._refresh_failure = (target, time.monotonic(), exc)
                logger.warning(
                    "Invoke: the live project failed to compile; still serving revision %s",
                    self._revision,
                    exc_info=True,
                )
                watch_metric("invoke_revision_failed", serving=self._revision, error=type(exc).__name__)
                return
            self._refresh_failure = None

    async def warm_up(self) -> None:
        """Compile now, at startup, so the first request does not pay for it. A failure is logged, not raised:
        the first request retries it."""
        try:
            await self.ensure_ready()
        except Exception:
            logger.warning("Invoke: project compile failed at startup, will retry on first use", exc_info=True)

    async def is_public(self, name: str) -> bool:
        await self.ensure_ready()
        agent = self._manifest.agents.get(name)
        return agent is not None and getattr(agent, "access", "private") == "public"

    def check_vars(self, name: str, template_vars: dict[str, str]) -> None:
        """Refuse vars the agent does not take, or whose values are not inert text.

        Names: a caller's vars also render ``abt.yaml``'s ``config:``, so a name the agent's prompt never uses could
        still reach project settings; and a mistyped name would silently run the agent on its default instead.

        Values: ``{{``, ``{%``, ``{#`` and NUL are refused. Compile and run already render a ``var()`` value as
        text, so this is an edge policy that keeps a caller's template syntax out of the run, not the only guard
        against it. NUL is the compiler's placeholder delimiter for masked code spans: a forged placeholder expands
        to that span, so a short value can become a huge prompt.
        """
        allowed = self._settable_vars.get(name)
        if allowed is None:
            from abt.context.jinja_refs import extract_optional_var_names, extract_required_var_names

            agent = self._manifest.agents.get(name)
            if agent is None:  # a newer checkout dropped it between the public check and this one
                raise AbtError(
                    f"agent '{name}' is not invokable (must exist with access: public)", code="E_LOOM_ACCESS_DENIED"
                )
            body = agent.raw_system_prompt
            allowed = self._settable_vars[name] = frozenset(
                extract_required_var_names(body) | extract_optional_var_names(body)
            )
        unknown = sorted(set(template_vars) - allowed)
        if unknown:
            accepts = f"It accepts: {', '.join(sorted(allowed))}." if allowed else "It takes no vars."
            raise AbtError(
                f"'vars' names the agent does not use: {', '.join(unknown)}. {accepts}",
                code="E_INVOKE_VARS_UNKNOWN",
            )
        not_inert = sorted(k for k, v in template_vars.items() if _TEMPLATE_SYNTAX.search(v))
        if not_inert:
            raise AbtError(
                f"'vars' values must not contain '{{{{', '{{%', '{{#' or NUL characters: {', '.join(not_inert)}",
                code="E_INVOKE_VARS_INVALID",
            )

    async def _build_with_vars(
        self, name: str, template_vars: dict[str, str]
    ) -> tuple[WritableManifest, AgentBuildTool]:
        """Compile *name* with the caller's vars: ``{{ var() }}`` is resolved at compile time, so the manifest compiled
        once at startup cannot carry them."""
        from abt import AgentBuildTool
        from abt.artifacts import compile_manifest

        # Selective, like `abt run -s AGENT`: another agent's unset required var must not fail this run. No partial-parse
        # cache: it is one slot shared by every run on the worker, and per-caller vars would only keep evicting it.
        manifest = await asyncio.to_thread(
            compile_manifest,
            self._project_root,
            cli_vars=template_vars,
            compile_selector=name,
            live=False,
            use_partial_parse=False,
        )
        tool = AgentBuildTool(
            self._project_root,
            manifest=manifest,
            publish_profile_env=self._profile.publish_env,
            **self._profile.runner_kwargs(),
        )
        return manifest, tool

    async def run(self, name: str, input_text: str, *, template_vars: dict[str, str] | None = None) -> InvokeOutcome:
        await self.ensure_ready()
        # One snapshot: a newer checkout can be swapped in while this run is still starting.
        serving = (self._manifest, self._tool)
        if template_vars:
            # Re-checked here, not only at submit: the request crossed a queue and may outlive a deploy.
            self.check_vars(name, template_vars)
        # Each run executes in its own task; the profile/runtime contextvars set when the tool was built
        # don't propagate here, so re-activate the project — scoped to just this agent, same as CLI
        # run/dispatch (unrelated agents' broken credentials elsewhere in the manifest must not block this invoke).
        from abt.artifacts.compile_workflow.required_scope import safe_required_scope_from_manifest
        from abt.commands._run_lifecycle import run_lifecycle_scope
        from abt.infra.run_identity import format_run_id
        from abt.runtime_context import activate_project

        # Same entry as `abt run`: `config.handlers.run_lifecycle` (audit) fires once per invocation, and the
        # guardrail context names the agent so per-agent `abt.yaml` overrides (`agents.<name>.config`) apply —
        # without it an invoked agent would run under looser limits than the same agent run any other way.
        try:
            # The deadline covers the per-run build too: it can fetch remote context and skills.
            async with asyncio.timeout(self._max_run_seconds) as deadline:
                manifest, tool = await self._build_with_vars(name, template_vars) if template_vars else serving
                scope = safe_required_scope_from_manifest(manifest, self._project_root, agent_names=[name])
                # The manifest's own config, not a re-read of ``abt.yaml``: a checkout swapped in after this
                # manifest compiled (or one that fails to) must not change the run.
                activate_project(
                    self._project_root,
                    publish_profile_env=self._profile.publish_env,
                    project_config=manifest.project_config,
                    **self._profile.runner_kwargs(),
                    required_namespaces=scope.credential_namespaces,
                    required_env_vars=scope.env_var_names,
                )
                async with run_lifecycle_scope(
                    manifest=manifest,
                    run_id=format_run_id(kind="run", subject=name),
                    target_profile=self._profile.target,
                    cli_args=["invoke", name],
                ) as lifecycle:
                    with guardrail_context_scope(GuardrailContext(agent_name=name)):
                        rr = await tool.run_by_name(name, input_text, final_response=False, run_id=lifecycle.run_id)
                    lifecycle.result = rr
        except TimeoutError as exc:
            # Only our own deadline: a TimeoutError the agent raised itself is an ordinary failure.
            if not deadline.expired():
                raise
            raise RunTimedOut(f"run exceeded {self._max_run_seconds:.0f}s and was cancelled") from exc
        return InvokeOutcome(
            ok=rr.ok,
            output=rr.text,
            tokens_in=rr.input_tokens,
            tokens_out=rr.output_tokens,
            error=rr.error or None,
        )


class QueueInvokeBackend:
    """HTTP side of the distributed invoke API: record the run, enqueue it, answer polls from the store."""

    def __init__(
        self, store: RunStore, queue: Any, invoker: AgentInvoker, *, max_queue_lag: int = DEFAULT_MAX_QUEUE_LAG
    ) -> None:
        self._store = store
        self._queue = queue
        self._invoker = invoker
        self._max_queue_lag = max_queue_lag
        self._parse_slots = asyncio.Semaphore(_PARSE_CONCURRENCY)

    async def submit(
        self,
        name: str,
        input_text: str,
        idempotency_key: str | None,
        *,
        template_vars: dict[str, str] | None = None,
    ) -> str | None:
        try:
            if not await self._invoker.is_public(name):
                return None
        except Exception as exc:
            logger.warning("Invoke: project could not be compiled", exc_info=True)
            raise InvokeUnavailable("project is not ready; retry") from exc
        template_vars = template_vars or None
        if template_vars:
            self._invoker.check_vars(name, template_vars)
        await self._reject_workflow_refs(name, input_text)
        lag = await self._queue_depth()
        try:
            if lag is not None and lag >= self._max_queue_lag:
                # Too deep to take new work, but a retry of a run already accepted is not new work: hand back its id.
                existing = await self._store.lookup(name, input_text, idempotency_key, template_vars=template_vars)
                if existing is None:
                    raise InvokeBusy(f"{lag} runs are already waiting for a worker; retry later")
                run_id, created = existing, False
            else:
                run_id, created = await self._store.create(
                    name, input_text, idempotency_key, template_vars=template_vars
                )
        except (IdempotencyConflict, InvokeBusy):
            raise
        except Exception as exc:
            logger.warning("Invoke: run store unavailable", exc_info=True)
            raise InvokeUnavailable("run store unavailable; retry") from exc
        await self._ensure_published(name, run_id, input_text, template_vars, created=created)
        return run_id

    async def get(self, name: str, run_id: str) -> dict[str, Any] | None:
        # Only an id this API could have issued is looked up; anything else cannot name a run.
        if not is_run_id(run_id):
            return None
        try:
            record = await self._store.get(run_id)
        except Exception as exc:
            logger.warning("Invoke: run store unavailable", exc_info=True)
            raise InvokeUnavailable("run store unavailable; retry") from exc
        if record is None or record.get("agent") != name:
            return None
        keys = (
            "run_id",
            "status",
            "output",
            "output_truncated",
            "ok",
            "tokens_in",
            "tokens_out",
            "error",
            "created_at",
            "updated_at",
        )
        payload = {key: record[key] for key in keys}
        # A cancel is pending until its worker has stopped the run (a record from before cancel existed lacks the key).
        payload["cancel_requested"] = bool(record.get("cancel_requested"))
        # `running` with nobody holding its lease: no worker is executing it right now (its worker died and the
        # queue has not redelivered it yet, or, without --acks-late, never will). `updated_at` cannot say this,
        # since a long healthy run does not change it either.
        try:
            payload["stalled"] = record["status"] == STATUS_RUNNING and not await self._store.lease_held(run_id)
        except Exception:
            payload["stalled"] = False
        return payload

    async def cancel(self, name: str, run_id: str) -> str | None:
        if not is_run_id(run_id):
            return None
        try:
            result = await self._store.cancel(run_id, agent=name)
        except Exception as exc:
            logger.warning(
                "Invoke run %s: could not cancel it (run store unavailable or contended)", run_id, exc_info=True
            )
            raise InvokeUnavailable("run store unavailable; retry") from exc
        if result is None:
            return None
        status, changed = result
        if changed:
            logger.info("Invoke run %s (%s): cancel requested, run is now %s", run_id, name, status)
            watch_metric("invoke_cancel_requested", agent=name, run_id=run_id)
            if status == STATUS_CANCELLED:
                watch_metric("invoke_cancelled", agent=name, run_id=run_id)
        return status

    async def _reject_workflow_refs(self, name: str, input_text: str) -> None:
        """A bare agent takes literal text (sources only resolve through a workflow), same rule as `abt run -p`:
        fail the caller here rather than send raw `{{ source(...) }}` to the model."""
        try:
            # The parse is CPU-bound and linear in the input: off the event loop, and a few at a time.
            async with self._parse_slots:
                await asyncio.to_thread(reject_unresolved_workflow_refs, input_text, agent_name=name)
        except AbtError as exc:
            raise AbtError(
                "'input' contains a {{ source(...) }} or {{ upstream(...) }} reference. Those resolve only inside "
                "a workflow; this API runs one agent with the literal 'input', so send the text the source would "
                "have fetched.",
                code=exc.code,
            ) from exc
        except ValueError:
            return  # not valid template syntax: the input is never rendered, so there is nothing to resolve

    async def _queue_depth(self) -> int | None:
        """Entries waiting unread on the dispatch stream, or ``None`` when that cannot be told (it must not block
        callers: publishing fails loudly enough if Redis is really down)."""
        try:
            return await self._queue.lag()
        except Exception:
            return None

    async def _ensure_published(
        self, name: str, run_id: str, input_text: str, template_vars: dict[str, str] | None, *, created: bool
    ) -> None:
        """Make sure the run's request is on the queue.

        Recording a run and publishing it are two writes, and the record is never undone: a failed publish (or a
        pod that died between the writes) leaves a run that is still ``queued`` and not ``published``, which the
        idempotent retry republishes. Undoing the record instead would hand a concurrent caller that already got
        this run id a 404. A worker that happens to hold two copies dedups them (see ``RunStore.claim``), so a
        spurious republish is harmless; it is rate-limited because every extra entry is queue lag for everyone."""
        if created:
            await self._publish(name, run_id, input_text, template_vars)
            return
        try:
            record = await self._store.get(run_id)
        except Exception:
            return
        if record is None or record["status"] != STATUS_QUEUED:
            return
        unpublished = record.get("published_at") is None
        if not unpublished and time.time() - record["created_at"] <= REPUBLISH_AFTER_SECONDS:
            return
        window = REPUBLISH_UNPUBLISHED_WINDOW_SECONDS if unpublished else REPUBLISH_WINDOW_SECONDS
        try:
            if not await self._store.claim_republish(run_id, window):
                return
        except Exception:
            return
        try:
            await self._publish(name, run_id, input_text, template_vars)
        except InvokeUnavailable:
            with contextlib.suppress(Exception):
                await self._store.release_republish(run_id)  # let the caller's next retry try again at once
            raise

    async def _publish(self, name: str, run_id: str, input_text: str, template_vars: dict[str, str] | None) -> None:
        request = DispatchRequest(
            selector=name, kind=KIND_AGENT, run_id=run_id, input_text=input_text, vars=template_vars or {}
        )
        try:
            await self._queue.publish(request.to_wire())
        except Exception as exc:
            logger.warning("Invoke run %s: could not enqueue", run_id, exc_info=True)
            raise InvokeUnavailable("could not enqueue run; retry") from exc
        watch_metric("invoke_enqueued", agent=name, run_id=run_id)
        try:
            await self._store.mark_published(run_id)
        except Exception:
            logger.warning("Invoke run %s: could not record that it was published", run_id, exc_info=True)


async def execute_invocation(store: RunStore, invoker: AgentInvoker, request: DispatchRequest) -> None:
    """Worker side: run one queued invoke request and record the outcome.

    An agent or infrastructure failure is a recorded ``failed`` run, never an exception: the queue entry is
    acked rather than retried, because re-running a failed LLM run repeats its cost and side effects.
    ``acks_late`` redelivery therefore only covers a worker that died mid-run.

    Raises :class:`~abt.watch.dispatcher.RunDeferred` when another worker holds the run: the entry must stay
    pending, not be acked, so it is picked up again if that worker turns out to have died.
    """
    run_id = request.run_id or ""
    try:
        await invoker.ensure_ready()
    except Exception as exc:
        # Not the run's fault and possibly transient (a remote skill fetch, a slow volume): leave the entry
        # pending rather than fail the caller's run, and let a healthy worker (or this one, later) take it.
        logger.warning("Invoke run %s: project is not ready on this worker, leaving it pending", run_id, exc_info=True)
        watch_metric("invoke_skipped", agent=request.selector, run_id=run_id, reason="not_ready")
        raise RunDeferred("the project is not ready on this worker") from exc
    owner = uuid.uuid4().hex
    claim = await store.claim(run_id, owner, agent=request.selector)
    if claim is Claim.FINISHED:
        logger.info("Invoke run %s is finished or unknown; skipping duplicate delivery", run_id)
        watch_metric("invoke_skipped", agent=request.selector, run_id=run_id, reason="finished")
        return
    if claim is Claim.HELD_ELSEWHERE:
        watch_metric("invoke_skipped", agent=request.selector, run_id=run_id, reason="in_flight")
        raise RunDeferred("another worker is executing it")
    try:
        if await store.cancel_requested(run_id):
            # Flagged before this worker took it (the one that held it died): never start the agent.
            outcome = _CANCELLED
            recorded = await _finish_with_retry(store, run_id, outcome)
        else:
            watch_metric(
                "invoke_started",
                agent=request.selector,
                run_id=run_id,
                delivery_count=request.delivery_count,
                has_vars=bool(request.vars),
            )
            outcome, recorded = await _run_and_record(store, invoker, request, owner)
    finally:
        await _release_quietly(store, run_id, owner)
    _report_outcome(request, outcome, recorded)


async def _run_and_record(
    store: RunStore, invoker: AgentInvoker, request: DispatchRequest, owner: str
) -> tuple[InvokeOutcome, bool]:
    run_id = request.run_id or ""
    cancelled = asyncio.Event()
    run = asyncio.create_task(_run_agent(invoker, request))
    renewer = asyncio.create_task(_keep_lease(store, run_id, owner, on_cancel=lambda: _stop_run(run, cancelled)))
    try:
        outcome = await _await_run(run, cancelled)
        return outcome, await _finish_with_retry(store, run_id, outcome)
    finally:
        renewer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await renewer


def _stop_run(run: asyncio.Task[InvokeOutcome], cancelled: asyncio.Event) -> bool:
    """Cancel the run's task. Returns whether it was still running (one that swallowed an earlier cancel is)."""
    cancelled.set()
    alive = not run.done()
    run.cancel()
    return alive


async def _await_run(run: asyncio.Task[InvokeOutcome], cancelled: asyncio.Event) -> InvokeOutcome:
    try:
        return await run
    except asyncio.CancelledError:
        # Only a cancel the caller asked for: any other is this worker shutting down, which must propagate.
        task = asyncio.current_task()
        if not cancelled.is_set() or (task is not None and task.cancelling()):
            raise
        return _CANCELLED


def _report_outcome(request: DispatchRequest, outcome: InvokeOutcome, recorded: bool) -> None:
    run_id = request.run_id
    if outcome.cancelled:
        # Not recorded means a cancel applied directly, or a result that landed first, already settled the record.
        if recorded:
            logger.info("Invoke run %s (%s): stopped and recorded cancelled", run_id, request.selector)
            watch_metric("invoke_cancelled", agent=request.selector, run_id=run_id)
        return
    fields = {"agent": request.selector, "run_id": run_id, "tokens_in": outcome.tokens_in}
    if recorded:
        watch_metric("invoke_completed", ok=outcome.ok, tokens_out=outcome.tokens_out, **fields)
    else:
        logger.warning("Invoke run %s finished but its record was already final or gone; result dropped", run_id)
        watch_metric("invoke_finish_failed", reason="record_final_or_gone", **fields)


async def _run_agent(invoker: AgentInvoker, request: DispatchRequest) -> InvokeOutcome:
    try:
        # Re-checked here, not only at submit: the request crossed a queue and may outlive a deploy.
        if await invoker.is_public(request.selector):
            return await invoker.run(request.selector, request.input_text or "", template_vars=request.vars or None)
        return InvokeOutcome(
            ok=False, error=f"agent '{request.selector}' is not invokable (must exist with access: public)"
        )
    except RunTimedOut as exc:
        logger.warning("Invoke run %s (%s) timed out: %s", request.run_id, request.selector, exc)
        return InvokeOutcome(ok=False, error=str(exc))
    except Exception as exc:
        logger.warning("Invoke run %s (%s) failed", request.run_id, request.selector, exc_info=True)
        return InvokeOutcome(ok=False, error=redact_sensitive_text(f"{type(exc).__name__}: {exc}"))


@functools.cache
def _transient_errors() -> tuple[type[BaseException], ...]:
    from abt.watch.queue import _import_redis

    return (OSError, TimeoutError, _import_redis()[1].RedisError)


async def _finish_with_retry(store: RunStore, run_id: str, outcome: InvokeOutcome) -> bool:
    """Record the outcome, riding out a Redis outage: the agent has already run, and failing here would leave the
    entry unacked so ``acks_late`` redelivers it and pays for the run a second time.

    Only connection-type errors are retried. Anything else means this particular result cannot be stored, which
    no retry fixes, so the run is recorded as failed instead of staying ``running`` until it expires."""
    delay = _FINISH_RETRY_DELAY_SECONDS
    for attempt in range(1, _FINISH_ATTEMPTS + 1):
        try:
            if outcome.cancelled:
                return await store.finish_cancelled(run_id)
            return await store.finish(
                run_id,
                ok=outcome.ok,
                output=outcome.output,
                tokens_in=outcome.tokens_in,
                tokens_out=outcome.tokens_out,
                error=outcome.error,
            )
        except _transient_errors():
            if attempt == _FINISH_ATTEMPTS:
                raise
            logger.warning("Invoke run %s: recording the result failed (attempt %d)", run_id, attempt, exc_info=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _FINISH_RETRY_MAX_DELAY_SECONDS)
        except Exception:
            logger.error(
                "Invoke run %s: the result cannot be stored; recording a failure instead", run_id, exc_info=True
            )
            return await store.finish(
                run_id,
                ok=False,
                output=None,
                tokens_in=outcome.tokens_in,
                tokens_out=outcome.tokens_out,
                error="the result could not be stored",
            )
    return False  # unreachable


async def _keep_lease(store: RunStore, run_id: str, owner: str, *, on_cancel: Callable[[], bool]) -> None:
    """Heartbeat: renew the run's lease until cancelled, and stop the run when it is cancelled. Never raises — a
    missed beat only risks the lease expiring, which is exactly what the lease timeout already allows for. A cancel
    is therefore noticed within one renew interval.

    *on_cancel* returns whether the run was still running. It is called again every beat after that: a tool that
    swallows the cancellation would otherwise keep the run, its slot and its lease for good."""
    stops = 0
    while True:
        await asyncio.sleep(LEASE_RENEW_SECONDS)
        try:
            if not await store.renew_lease(run_id, owner):
                logger.warning("Invoke run %s: lease lost; another worker may take it over", run_id)
            # Keeps renewing after a cancel: recording it can take a while, and the lease must hold until then.
            if await store.cancel_requested(run_id) and on_cancel():
                stops += 1
                if stops == 1:
                    logger.info("Invoke run %s: cancel requested, stopping the run", run_id)
                else:
                    logger.warning(
                        "Invoke run %s: still running %d beats after its cancel was requested; cancelling it again "
                        "(a tool may be ignoring cancellation)",
                        run_id,
                        stops - 1,
                    )
        except Exception:
            logger.warning("Invoke run %s: lease renewal failed", run_id, exc_info=True)


async def _release_quietly(store: RunStore, run_id: str, owner: str) -> None:
    try:
        await store.release_lease(run_id, owner)
    except Exception:
        logger.warning("Invoke run %s: could not release lease (it expires on its own)", run_id, exc_info=True)
