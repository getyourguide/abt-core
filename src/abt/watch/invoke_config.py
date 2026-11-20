"""Settings for the agent invoke API, kept import-light so the CLI and SDK can use them without loading the runtime."""

from __future__ import annotations

from dataclasses import dataclass

#: Default for ``InvokeApiConfig.max_queue_lag``: ``POST`` is refused (429) while this many entries wait unread on
#: the shared dispatch stream. Past the stream's ``MAXLEN`` trim, unread entries — other callers' runs and trigger
#: jobs — are dropped, and every extra queued run is one more paid LLM run nobody is ready to start.
DEFAULT_MAX_QUEUE_LAG = 1000
#: Default time a run stays pollable after it last changed state (see ``InvokeApiConfig.run_ttl_seconds``).
DEFAULT_RUN_TTL_SECONDS = 24 * 3600
#: Wall-clock ceiling for one invoked run unless the worker is told otherwise. The agent's own ``run_timeout``
#: middleware normally ends a run first; this is the backstop for an agent without one, or a tool call that hangs.
DEFAULT_MAX_RUN_SECONDS = 3600.0


@dataclass(frozen=True, slots=True)
class InvokeApiConfig:
    """How a worker serves the invoke API over HTTP (``abt watch consume --serve-api``)."""

    #: Bearer token every request must present. Required unless *allow_unauthenticated*.
    token: str | None = None
    #: Serve without any authentication: every caller that can reach the port can run public agents.
    allow_unauthenticated: bool = False
    #: ``POST`` answers 429 while this many entries wait unread on the dispatch stream.
    max_queue_lag: int = DEFAULT_MAX_QUEUE_LAG
    #: How long a run stays pollable after it last changed state. Chosen by the pod that creates the run and
    #: recorded on it, so every pod that updates the run later applies the same value.
    run_ttl_seconds: int = DEFAULT_RUN_TTL_SECONDS

    def __post_init__(self) -> None:
        if not self.token and not self.allow_unauthenticated:
            raise ValueError(
                "The invoke API requires a bearer token: it runs agents for any caller that can reach the port. "
                "Pass allow_unauthenticated=True to serve it without one."
            )
        if self.max_queue_lag < 1 or self.run_ttl_seconds < 1:
            raise ValueError("max_queue_lag and run_ttl_seconds must be at least 1")
