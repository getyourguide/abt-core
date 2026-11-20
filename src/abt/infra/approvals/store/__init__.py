"""ApprovalStore — persistence layer for approval rows and thread leases.

Backends are pluggable via :data:`APPROVAL_STORE_PROVIDERS`; :func:`get_approval_store`
dispatches on ``abt.yaml`` ``approvals.store.backend`` (default ``sqlite``).
"""

from __future__ import annotations

from abt.infra.approvals.models import PendingPrompt, UnauthorizedAttempt
from abt.infra.approvals.store.helpers import canonical_config_hash, strip_secrets
from abt.infra.approvals.store.memory_store import InMemoryApprovalStore
from abt.infra.approvals.store.protocols import (
    ApprovalStore,
    ApprovalStoreProvider,
    PendingPromptQueue,
    UnauthorizedAttemptLog,
)
from abt.infra.approvals.store.providers import (
    APPROVAL_STORE_PROVIDERS,
    InMemoryApprovalStoreProvider,
    SqliteApprovalStoreProvider,
    _read_store_spec,  # noqa: F401 — re-exported for the approvals CLI
    get_approval_store,
    register_approval_store_provider,
    store_spec_from_approvals,
)
from abt.infra.approvals.store.sqlite_store import SqliteApprovalStore

__all__ = [
    "APPROVAL_STORE_PROVIDERS",
    "ApprovalStore",
    "ApprovalStoreProvider",
    "InMemoryApprovalStore",
    "InMemoryApprovalStoreProvider",
    "PendingPrompt",
    "PendingPromptQueue",
    "SqliteApprovalStore",
    "SqliteApprovalStoreProvider",
    "UnauthorizedAttempt",
    "UnauthorizedAttemptLog",
    "canonical_config_hash",
    "get_approval_store",
    "register_approval_store_provider",
    "store_spec_from_approvals",
    "strip_secrets",
]
