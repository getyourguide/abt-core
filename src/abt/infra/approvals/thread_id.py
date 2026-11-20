"""Approval thread_id derivation choke point.

Same thread_id → same checkpoint → same pending approvals polled at resume.
That is the only reuse contract users need to know.

CLI ``--approval-thread-id`` input is prefixed ``custom:`` to avoid collision
with derived ids (which use ``<workflow>::<run_id>`` format).
Colons are reserved; passing a raw ``foo::bar`` string raises immediately.

Note: ``abt dispatch`` exposes two distinct CLI flags:
  * ``--thread-id`` — the *checkpoint* thread_id (conversation identity).
  * ``--approval-thread-id`` — the *approval* thread_id (HITL row identity).
Only the latter reaches this module; the former is resolved earlier in
``abt.checkpoint.thread_id``.
"""

from __future__ import annotations

_RESERVED_PATTERN = "::"


def resolve_approval_thread_id(
    *,
    cli_thread_id: str | None,
    checkpoint_thread_id: str | None,
    workflow_name: str,
) -> str:
    """Return the stable thread_id for approval-row persistence.

    Priority:
    1. CLI ``--approval-thread-id`` (verbatim, prefixed ``custom:`` for
       namespace isolation)
    2. Checkpoint thread_id already resolved by ``build_checkpoint_spec``
    3. Derived: ``<workflow_name>::dispatch``

    CLI input must not contain ``::`` (reserved separator).
    """
    if cli_thread_id:
        raw = str(cli_thread_id).strip()
        if _RESERVED_PATTERN in raw:
            raise ValueError(
                f"--approval-thread-id value {raw!r} contains '::' which is reserved. "
                "Use a plain identifier (e.g. '--approval-thread-id my-run-123')."
            )
        return f"custom:{raw}"

    if checkpoint_thread_id:
        return checkpoint_thread_id

    return f"{workflow_name}::dispatch"


__all__ = ["resolve_approval_thread_id"]
