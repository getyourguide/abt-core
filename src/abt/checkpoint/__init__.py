"""Pluggable LangGraph checkpointing for abt-core.

Public surface::

    from abt.checkpoint import (
        CheckpointSpec,
        build_checkpoint_spec,
        CheckpointConfigError,
        resolve_thread_id,
        checkpoint_backend,
        wrap_checkpointer,
        resolve_checkpointer,
        get_backend,
    )
"""

from abt.checkpoint.protocols import CheckpointerProvider
from abt.checkpoint.registry import checkpoint_backend, get_backend, resolve_checkpointer, wrap_checkpointer
from abt.checkpoint.spec import CheckpointConfig, CheckpointSpec, build_checkpoint_spec
from abt.checkpoint.thread_id import CheckpointConfigError, resolve_thread_id

__all__ = [
    "CheckpointConfig",
    "CheckpointConfigError",
    "CheckpointSpec",
    "CheckpointerProvider",
    "build_checkpoint_spec",
    "checkpoint_backend",
    "get_backend",
    "resolve_checkpointer",
    "resolve_thread_id",
    "wrap_checkpointer",
]
