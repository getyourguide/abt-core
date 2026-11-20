"""Thread-id resolution with full precedence logic."""

from __future__ import annotations


class CheckpointConfigError(Exception):
    """Raised when a persistent backend is selected but no thread_id can be derived."""


def resolve_thread_id(
    *,
    explicit: str | None,
    source_keys: list[str],
    agent_name: str,
    backend: str,
) -> str:
    """Derive the canonical thread_id for one run.

    Precedence (highest wins):
    1. *explicit* — ``--thread-id`` CLI flag or ``checkpoint.thread_id`` in YAML.
    2. *source_keys* — non-empty keys from source adapters, sorted + joined with ``|``
       for deterministic multi-source composition.
    3. *agent_name* — only valid for the ``memory`` backend (ephemeral per run).

    Raises :class:`CheckpointConfigError` when a persistent backend is active and
    neither an explicit id nor derivable source keys are available.
    """
    explicit_stripped = explicit.strip() if explicit is not None else None
    if explicit_stripped:
        return explicit_stripped

    filtered = [k for k in source_keys if k and str(k).strip()]
    if filtered:
        return "|".join(sorted(filtered))

    if backend == "memory":
        # Memory is ephemeral: agent_name is a stable-enough key since each run
        # starts fresh regardless (checkpoints never persist across processes).
        return agent_name

    raise CheckpointConfigError(
        f"Backend {backend!r} requires a thread_id but none could be derived. "
        "Pass --thread-id, declare a source with a thread_key, or use --ephemeral."
    )


__all__ = ["CheckpointConfigError", "resolve_thread_id"]
