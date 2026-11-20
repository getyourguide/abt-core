"""DynamoDB-backed :class:`~abt.infra.approvals.store.ApprovalStore` backend.

Single-table design.  One physical DynamoDB table holds four logical item kinds,
discriminated by the partition-key prefix:

    ``APPROVAL#<approval_id>  / META``                  → one approval row
    ``APPROVAL#<approval_id>  / AUDIT#<monotonic>``     → unauthorized-attempt audit record
    ``LEASE#<thread_id>       / LEASE``                 → thread lease (TTL-managed)
    ``QUEUE#<thread_id>       / PROMPT#<monotonic>``    → queued pending prompts

Queries on ``thread_id`` go through a single GSI (default name ``GSI1``) whose
partition key mirrors the thread id; the sort key carries the ISO-8601
``created_at`` so approvals per thread are naturally chronologically ordered.

Atomicity / CAS semantics mirror :class:`SqliteApprovalStore` exactly:

    - ``create`` uses ``attribute_not_exists(<pk>)`` for idempotent inserts.
    - ``update_decision`` / ``mark_*`` use ``ConditionExpression`` to flip
      ``pending → resolved/orphaned/failed/cancelled/expired`` only if no
      concurrent writer won the race — a :class:`ConditionalCheckFailedException`
      from boto3 is translated into ``return False`` / a silent no-op.
    - ``acquire_thread_lease`` is a single conditional ``PutItem`` that takes
      over a lease iff either (a) no item exists, (b) the previous lease has
      expired, or (c) the caller already owns it (renewing ``expires_at``).

TTL support: the ``ttl`` attribute on lease items is set to the UNIX
epoch at which DynamoDB should garbage-collect the row.  Callers still check
``expires_at < now`` inside the CAS (DynamoDB TTL is eventually consistent —
up to 48 h lag).  Non-lease items omit the TTL attribute so they persist
indefinitely.

Fixed key schema
----------------
The table layout is not configurable: hash/range keys are ``PK``/``SK``, the
thread index is ``GSI1`` (``GSI1PK``/``GSI1SK``) and the TTL attribute is ``ttl``.
:func:`required_table_schema` returns the matching table definition.

The entity key *values* (``APPROVAL#``, ``LEASE#``, ``QUEUE#``, ``THREAD#``
prefixes and the ``META`` / ``LEASE`` / ``AUDIT#`` / ``PROMPT#`` sort-key
markers) are semantic discriminators, not schema — they stay hard-coded.

Install the extra:  ``uv pip install 'abt-core[approvals-dynamodb] @ git+https://github.com/getyourguide/abt-core.git'``

Table provisioning is the deployer's responsibility; see
:func:`required_table_schema` for the CloudFormation / Terraform spec that
matches this layout.  A :func:`_ensure_table` helper is provided
only for tests using ``moto``.
"""

from __future__ import annotations

import heapq
import json
import os
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from abt.exceptions import AbtError
from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalStatus,
    PendingPrompt,
    UnauthorizedAttempt,
)
from abt.infra.approvals.store.helpers import parse_dt
from abt.log import get_logger

log = get_logger(__name__)

_ISO = "%Y-%m-%dT%H:%M:%S.%f"

# ---------------------------------------------------------------------------
# Fixed table layout.  Centralised so the docs, helper, and store read from one
# place.
# ---------------------------------------------------------------------------
_PARTITION_KEY = "PK"
_SORT_KEY = "SK"
_GSI = "GSI1"
_GSI_PARTITION_KEY = "GSI1PK"
_GSI_SORT_KEY = "GSI1SK"
_TTL_ATTRIBUTE = "ttl"


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.strftime(_ISO)


def _monotonic_sk(prefix: str) -> str:
    """Sort key that is monotonic within a nanosecond and globally unique.

    ``time.time_ns()`` is monotonic within a process; the short random suffix
    prevents clashes when two writers produce the same nanosecond (possible
    under heavy concurrency on some platforms).
    """
    return f"{prefix}#{time.time_ns():020d}#{secrets.token_hex(4)}"


def _row_to_approval(item: dict[str, Any]) -> Approval:
    handle_raw = item.get("handle_json")
    handle: dict[str, Any] | None = json.loads(handle_raw) if handle_raw else None
    return Approval(
        approval_id=item["approval_id"],
        thread_id=item["thread_id"],
        workflow_name=item["workflow_name"],
        interrupt_id=item.get("interrupt_id") or "",
        tool_call_id=item.get("tool_call_id") or "",
        tool_name=item["tool_name"],
        tool_args_hash=item.get("tool_args_hash") or "",
        resource_name=item.get("resource_name") or "",
        resource_type=item.get("resource_type") or "",
        status=ApprovalStatus(item["status"]),
        handle=handle,
        config_nonsecret_json=item.get("config_nonsecret_json") or "{}",
        config_hash=item.get("config_hash") or "",
        prompt_index=int(item.get("prompt_index") or 0),
        created_at=parse_dt(item.get("created_at")) or _now(),
        decided_at=parse_dt(item.get("decided_at")),
        decided_by=item.get("decided_by"),
        decision=ApprovalDecision(item["decision"]) if item.get("decision") else None,
    )


def required_table_schema() -> dict[str, Any]:
    """Return the CloudFormation-shaped table definition callers should provision.

    Exposed as a helper (rather than auto-creating tables at runtime) so
    deployers keep full control over capacity mode, encryption, backups, tags.
    The returned dict can be passed verbatim to
    ``boto3.client('dynamodb').create_table(TableName=..., **required_table_schema())``.

    The attribute names are the ones :class:`DynamoDbApprovalStore` reads and
    writes; a table with a different layout fails with a ``ValidationException``
    at the first write.
    """
    return {
        "KeySchema": [
            {"AttributeName": _PARTITION_KEY, "KeyType": "HASH"},
            {"AttributeName": _SORT_KEY, "KeyType": "RANGE"},
        ],
        "AttributeDefinitions": [
            {"AttributeName": _PARTITION_KEY, "AttributeType": "S"},
            {"AttributeName": _SORT_KEY, "AttributeType": "S"},
            {"AttributeName": _GSI_PARTITION_KEY, "AttributeType": "S"},
            {"AttributeName": _GSI_SORT_KEY, "AttributeType": "S"},
        ],
        "GlobalSecondaryIndexes": [
            {
                "IndexName": _GSI,
                "KeySchema": [
                    {"AttributeName": _GSI_PARTITION_KEY, "KeyType": "HASH"},
                    {"AttributeName": _GSI_SORT_KEY, "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        "BillingMode": "PAY_PER_REQUEST",
    }


class DynamoDbApprovalStore:
    """DynamoDB-backed approval store (see module docstring for schema).

    Thread-safe: each call issues one DynamoDB API request; ``boto3`` clients
    are safe to share across threads, and no mutable in-process state is kept
    beyond the client reference itself.

    Every DynamoDB name used in the underlying ``ConditionExpression`` /
    ``FilterExpression`` strings goes through :pydata:`ExpressionAttributeNames`
    placeholders, so attribute names that collide with DynamoDB reserved
    words (``TTL``, …) need no special escaping.
    """

    def __init__(
        self,
        *,
        table_name: str,
        region_name: str | None = None,
        endpoint_url: str | None = None,
        resource: Any = None,
    ) -> None:
        if not table_name:
            raise ValueError("DynamoDbApprovalStore requires a non-empty table_name.")
        self._pk = _PARTITION_KEY
        self._sk = _SORT_KEY
        self._gsi_name = _GSI
        self._gsi_pk = _GSI_PARTITION_KEY
        self._gsi_sk = _GSI_SORT_KEY
        self._ttl_attr = _TTL_ATTRIBUTE
        if resource is None:
            import boto3

            kwargs: dict[str, Any] = {}
            if region_name:
                kwargs["region_name"] = region_name
            if endpoint_url:
                kwargs["endpoint_url"] = endpoint_url
            resource = boto3.resource("dynamodb", **kwargs)
        self._table = resource.Table(table_name)

    # ------------------------------------------------------------------
    # Key helpers
    # ------------------------------------------------------------------

    def _approval_keys(self, approval_id: str) -> dict[str, str]:
        return {self._pk: f"APPROVAL#{approval_id}", self._sk: "META"}

    def _lease_keys(self, thread_id: str) -> dict[str, str]:
        return {self._pk: f"LEASE#{thread_id}", self._sk: "LEASE"}

    @staticmethod
    def _audit_pk_value(approval_id: str) -> str:
        return f"APPROVAL#{approval_id}"

    @staticmethod
    def _queue_pk_value(thread_id: str) -> str:
        return f"QUEUE#{thread_id}"

    def _query_all(self, **query_kwargs: Any) -> list[dict[str, Any]]:
        """Run a ``Query`` following every ``LastEvaluatedKey`` page.

        DynamoDB ``Query`` returns at most 1 MB per page — the built-in
        pagination gate.  Every list method in this store follows *all*
        pages because:

          * ``drain_pending_prompts`` **must** see every row or it
            silently leaves items queued,
          * list methods over audit logs and GSI-projected thread views
            grow unboundedly in pathological workloads and we prefer
            correctness over micro-optimisation.

        The caller supplies the full kwargs a ``self._table.query(**...)``
        call would take; this helper only threads ``ExclusiveStartKey``
        through the loop.
        """
        items: list[dict[str, Any]] = []
        while True:
            resp = self._table.query(**query_kwargs)
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return items
            query_kwargs["ExclusiveStartKey"] = lek

    # ------------------------------------------------------------------
    # Approval CRUD
    # ------------------------------------------------------------------

    def create(self, approval: Approval) -> None:
        """Insert a new pending approval row.  No-op if approval_id already exists.

        Semantics match :meth:`SqliteApprovalStore.create`: the DynamoDB
        ``ConditionExpression="attribute_not_exists(#pk)"`` gives us an atomic
        insert-or-skip.  A concurrent duplicate create is silently ignored so
        retries (e.g. Lambda redelivery) remain idempotent.
        """
        from botocore.exceptions import ClientError

        item: dict[str, Any] = {
            **self._approval_keys(approval.approval_id),
            "approval_id": approval.approval_id,
            "thread_id": approval.thread_id,
            "workflow_name": approval.workflow_name,
            "interrupt_id": approval.interrupt_id,
            "tool_call_id": approval.tool_call_id,
            "tool_name": approval.tool_name,
            "tool_args_hash": approval.tool_args_hash,
            "resource_name": approval.resource_name,
            "resource_type": approval.resource_type,
            "status": approval.status.value,
            "config_nonsecret_json": approval.config_nonsecret_json,
            "config_hash": approval.config_hash,
            "prompt_index": approval.prompt_index,
            "created_at": _iso(approval.created_at),
            # GSI1: thread-scoped view, chronological within a thread.
            self._gsi_pk: f"THREAD#{approval.thread_id}",
            self._gsi_sk: _iso(approval.created_at),
        }
        if approval.handle is not None:
            item["handle_json"] = json.dumps(approval.handle)
        if approval.decided_at is not None:
            item["decided_at"] = _iso(approval.decided_at)
        if approval.decided_by is not None:
            item["decided_by"] = approval.decided_by
        if approval.decision is not None:
            item["decision"] = approval.decision.value

        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(#pk)",
                ExpressionAttributeNames={"#pk": self._pk},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return  # idempotent no-op
            raise

    def update_handle(self, approval_id: str, handle: dict[str, Any]) -> None:
        """Persist the provider handle after the external artefact is created."""
        self._table.update_item(
            Key=self._approval_keys(approval_id),
            UpdateExpression="SET handle_json = :h",
            ExpressionAttributeValues={":h": json.dumps(handle)},
        )

    def update_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        """Atomic CAS: flip pending → resolved.

        Returns ``True`` iff this call won the race.  Any other status (already
        resolved, orphaned, failed, …) causes a
        :class:`ConditionalCheckFailedException` which we translate to ``False``.
        """
        from botocore.exceptions import ClientError

        try:
            self._table.update_item(
                Key=self._approval_keys(approval_id),
                UpdateExpression=(
                    "SET #status = :new_status, decision = :decision, "
                    "decided_by = :decided_by, decided_at = :decided_at"
                ),
                ConditionExpression="#status = :expected",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":new_status": ApprovalStatus.resolved.value,
                    ":expected": ApprovalStatus.pending.value,
                    ":decision": decision.value,
                    ":decided_by": decided_by,
                    ":decided_at": _iso(_now()),
                },
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def record_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        decided_by: str,
    ) -> bool:
        """Set the decision on a pending row, leaving it pending for the next resume phase."""
        from botocore.exceptions import ClientError

        try:
            self._table.update_item(
                Key=self._approval_keys(approval_id),
                UpdateExpression="SET decision = :decision, decided_by = :decided_by, decided_at = :decided_at",
                ConditionExpression="#status = :expected AND attribute_not_exists(decision)",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":expected": ApprovalStatus.pending.value,
                    ":decision": decision.value,
                    ":decided_by": decided_by,
                    ":decided_at": _iso(_now()),
                },
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def _transition_pending_to(self, approval_id: str, new_status: ApprovalStatus) -> None:
        """Shared helper: CAS pending → *new_status*; silent no-op otherwise."""
        from botocore.exceptions import ClientError

        try:
            self._table.update_item(
                Key=self._approval_keys(approval_id),
                UpdateExpression="SET #status = :new_status",
                ConditionExpression="#status = :expected",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":new_status": new_status.value,
                    ":expected": ApprovalStatus.pending.value,
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return
            raise

    def mark_orphaned(self, approval_id: str) -> None:
        self._transition_pending_to(approval_id, ApprovalStatus.orphaned)

    def mark_failed(self, approval_id: str) -> None:
        self._transition_pending_to(approval_id, ApprovalStatus.failed)

    def mark_expired(self, approval_id: str) -> None:
        self._transition_pending_to(approval_id, ApprovalStatus.expired)

    def mark_cancelled(self, approval_id: str) -> None:
        """CAS to cancelled from pending, orphaned, or failed (matches SQLite semantics)."""
        from botocore.exceptions import ClientError

        try:
            self._table.update_item(
                Key=self._approval_keys(approval_id),
                UpdateExpression="SET #status = :new_status",
                ConditionExpression="#status IN (:p, :o, :f)",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":new_status": ApprovalStatus.cancelled.value,
                    ":p": ApprovalStatus.pending.value,
                    ":o": ApprovalStatus.orphaned.value,
                    ":f": ApprovalStatus.failed.value,
                },
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return
            raise

    def get(self, approval_id: str) -> Approval | None:
        resp = self._table.get_item(Key=self._approval_keys(approval_id))
        item = resp.get("Item")
        return _row_to_approval(item) if item else None

    def list_pending_for_thread(self, thread_id: str) -> list[Approval]:
        return [a for a in self.list_for_thread(thread_id) if a.status == ApprovalStatus.pending]

    def list_for_thread(self, thread_id: str) -> list[Approval]:
        """Return every approval for *thread_id*, ordered by ``created_at``.

        Uses the configured GSI's ``thread_id`` partition; filtering
        pending-only (the far more common case) is done in Python since the
        cardinality per thread is tiny (typically 0-5).  Saves one
        FilterExpression round-trip and keeps the DynamoDB schema simple.
        """
        from boto3.dynamodb.conditions import Key

        items = self._query_all(
            IndexName=self._gsi_name,
            KeyConditionExpression=Key(self._gsi_pk).eq(f"THREAD#{thread_id}"),
        )
        # Defensive: only include approval items (the GSI is thread-scoped
        # and only approvals project into it, but callers might add other
        # GSI users later).
        approvals = [_row_to_approval(it) for it in items if it.get(self._sk) == "META"]
        approvals.sort(key=lambda a: a.created_at)
        return approvals

    def list_all(self, limit: int = 200) -> list[Approval]:
        """Return up to *limit* most-recent approvals across all threads.

        Implemented as a ``Scan`` of the ``GSI1`` index. Only approval rows carry the index keys,
        so leases, prompt queues, audit records and any foreign items sharing the table are never
        read. Still a full pass over every approval row: intended for ``abt approvals list`` style
        admin commands, not hot paths. Use :meth:`list_for_thread` (a ``Query``) when the thread is known.

        Scan order is by key hash, not by time, so every page is read before the newest
        *limit* are known; only those are kept in memory while scanning.
        """
        from boto3.dynamodb.conditions import Attr
        from botocore.exceptions import ClientError

        newest: list[Approval] = []
        # Redundant while only approval rows carry GSI1 keys; kept so a future item type that writes them
        # cannot leak into approval listings.
        scan_kwargs: dict[str, Any] = {
            "IndexName": self._gsi_name,
            "FilterExpression": Attr(self._pk).begins_with("APPROVAL#") & Attr(self._sk).eq("META"),
        }
        while True:
            try:
                resp = self._table.scan(**scan_kwargs)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "AccessDeniedException":
                    raise
                raise AbtError(
                    f"Listing approvals needs dynamodb:Scan on the index ARN of table {self._table.name!r} "
                    f"(arn:aws:dynamodb:<region>:<account>:table/{self._table.name}/index/{self._gsi_name}), "
                    f"and dynamodb:Query on it for --thread-id: {exc}",
                    code="E_APPROVAL_STORE_ACCESS_DENIED",
                    exit_code=1,
                ) from exc
            page = [_row_to_approval(it) for it in resp.get("Items", [])]
            newest = heapq.nlargest(limit, [*newest, *page], key=lambda a: a.created_at)
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return newest
            scan_kwargs["ExclusiveStartKey"] = lek

    # ------------------------------------------------------------------
    # Thread-lease table
    # ------------------------------------------------------------------

    def acquire_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        """Atomic TTL lease.  Returns True iff we now own it.

        The conditional ``PutItem`` takes the lease when any of the following
        hold:

            1. no lease row exists for this thread (fresh lease), or
            2. the previous lease has expired (``expires_at < now``), or
            3. the caller already owns the lease (self-renewal — same semantics
               as :class:`SqliteApprovalStore`).

        DynamoDB's native TTL attribute handles background cleanup; the
        ``expires_at < :now`` condition handles the foreground race when TTL
        hasn't yet GC'd the row (eventually consistent, up to 48 h).
        """
        from botocore.exceptions import ClientError

        now_ts = time.time()
        expires_ts = now_ts + ttl_seconds
        expires_iso = datetime.fromtimestamp(expires_ts, tz=UTC).strftime(_ISO)
        now_iso = datetime.fromtimestamp(now_ts, tz=UTC).strftime(_ISO)

        item = {
            **self._lease_keys(thread_id),
            "thread_id": thread_id,
            "owner": owner,
            "expires_at": expires_iso,
            self._ttl_attr: int(expires_ts),
        }
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression=("attribute_not_exists(#pk) OR expires_at < :now OR #o = :owner"),
                ExpressionAttributeNames={"#pk": self._pk, "#o": "owner"},
                ExpressionAttributeValues={":now": now_iso, ":owner": owner},
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def release_thread_lease(self, thread_id: str, owner: str) -> None:
        from botocore.exceptions import ClientError

        try:
            self._table.delete_item(
                Key=self._lease_keys(thread_id),
                ConditionExpression="#o = :owner",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":owner": owner},
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return  # someone else owns it; ignore
            raise

    def renew_thread_lease(
        self,
        thread_id: str,
        owner: str,
        ttl_seconds: int = 300,
    ) -> bool:
        from botocore.exceptions import ClientError

        now_ts = time.time()
        expires_ts = now_ts + ttl_seconds
        expires_iso = datetime.fromtimestamp(expires_ts, tz=UTC).strftime(_ISO)

        try:
            self._table.update_item(
                Key=self._lease_keys(thread_id),
                UpdateExpression="SET expires_at = :e, #ttl = :t",
                ConditionExpression="#o = :owner",
                ExpressionAttributeNames={"#o": "owner", "#ttl": self._ttl_attr},
                ExpressionAttributeValues={
                    ":e": expires_iso,
                    ":t": int(expires_ts),
                    ":owner": owner,
                },
            )
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    # ------------------------------------------------------------------
    # Unauthorized-attempt audit log
    # ------------------------------------------------------------------

    def append_unauthorized_attempt(self, approval_id: str, identity: str, reason: str) -> None:
        """Append-only audit record.  Never updated, never deduplicated."""
        attempted_at = _now()
        self._table.put_item(
            Item={
                self._pk: self._audit_pk_value(approval_id),
                self._sk: _monotonic_sk("AUDIT"),
                "approval_id": approval_id,
                "identity": identity,
                "reason": reason,
                "attempted_at": _iso(attempted_at),
            }
        )

    def list_unauthorized_attempts(self, approval_id: str) -> list[UnauthorizedAttempt]:
        from boto3.dynamodb.conditions import Key

        items = self._query_all(
            KeyConditionExpression=(
                Key(self._pk).eq(self._audit_pk_value(approval_id)) & Key(self._sk).begins_with("AUDIT#")
            ),
        )
        return [
            UnauthorizedAttempt(
                approval_id=it["approval_id"],
                identity=it["identity"],
                reason=it["reason"],
                attempted_at=parse_dt(it.get("attempted_at")) or _now(),
            )
            for it in items
        ]

    # ------------------------------------------------------------------
    # Pending-prompts queue
    # ------------------------------------------------------------------

    def enqueue_pending_prompt(
        self,
        thread_id: str,
        prompt: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        enqueued_at = _now()
        self._table.put_item(
            Item={
                self._pk: self._queue_pk_value(thread_id),
                self._sk: _monotonic_sk("PROMPT"),
                "thread_id": thread_id,
                "prompt": prompt,
                "metadata_json": json.dumps(metadata or {}, sort_keys=True, default=str),
                "enqueued_at": _iso(enqueued_at),
            }
        )

    def _query_queue(self, thread_id: str) -> list[dict[str, Any]]:
        """Single DynamoDB Query — paginated — for this thread's prompt queue."""
        from boto3.dynamodb.conditions import Key

        return self._query_all(
            KeyConditionExpression=(
                Key(self._pk).eq(self._queue_pk_value(thread_id)) & Key(self._sk).begins_with("PROMPT#")
            ),
        )

    @staticmethod
    def _items_to_prompts(items: list[dict[str, Any]]) -> list[PendingPrompt]:
        return [
            PendingPrompt(
                thread_id=it["thread_id"],
                prompt=it["prompt"],
                metadata=json.loads(it.get("metadata_json") or "{}"),
                enqueued_at=parse_dt(it.get("enqueued_at")) or _now(),
            )
            for it in items
        ]

    def list_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        return self._items_to_prompts(self._query_queue(thread_id))

    def drain_pending_prompts(self, thread_id: str) -> list[PendingPrompt]:
        """Return and delete all queued prompts for *thread_id*.

        DynamoDB has no transactional SELECT + DELETE across an arbitrary
        number of items, so we Query (paginated over ``LastEvaluatedKey``)
        and then delete each item with ``ReturnValues=ALL_OLD``. Only items
        whose delete actually removed them are returned, so two concurrent
        drainers never both hand back the same prompt. Prompts enqueued after
        the Query are left for the next drain.
        """
        drained: list[dict[str, Any]] = []
        for it in self._query_queue(thread_id):
            resp = self._table.delete_item(
                Key={self._pk: it[self._pk], self._sk: it[self._sk]},
                ReturnValues="ALL_OLD",
            )
            if resp.get("Attributes"):
                drained.append(resp["Attributes"])
        return self._items_to_prompts(drained)


# ---------------------------------------------------------------------------
# Provider + lazy self-registration
# ---------------------------------------------------------------------------


class DynamoDbApprovalStoreProvider:
    """Provider for :class:`DynamoDbApprovalStore`.

    All config keys are overridable via environment variables so the same
    container image can be driven by Lambda / ECS task definitions without a
    config-file edit.

    Table identity:

    - ``table_name`` — required.  Env: ``ABT_APPROVALS_DYNAMODB_TABLE``.
    - ``region_name`` — AWS region.  Env:
      ``ABT_APPROVALS_DYNAMODB_REGION`` (falls back to boto3's default chain).
    - ``endpoint_url`` — custom endpoint for DynamoDB Local / moto.  Env:
      ``ABT_APPROVALS_DYNAMODB_ENDPOINT``.
    """

    @staticmethod
    def _resolve(config: dict[str, Any], key: str, env: str, default: str | None = None) -> str | None:
        """Resolve one value: explicit ``config`` key wins over env var.

        Blank / whitespace-only values count as absent so the env var — and
        then *default* — can supply a value.  Callers who pass a non-empty
        ``default`` are guaranteed a non-empty return value.
        """
        raw = config.get(key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            raw = os.environ.get(env, "")
        value = str(raw).strip()
        return value or default

    @staticmethod
    def build(project_root: Path, config: dict[str, Any]) -> DynamoDbApprovalStore:
        del project_root  # unused — DynamoDB has no workspace-relative paths

        resolve = DynamoDbApprovalStoreProvider._resolve

        table_name = resolve(config, "table_name", "ABT_APPROVALS_DYNAMODB_TABLE")
        if not table_name:
            raise ValueError(
                "DynamoDB approval store requires 'table_name'.  Set it in "
                "abt.yaml 'approvals.store.config.table_name' or export "
                "ABT_APPROVALS_DYNAMODB_TABLE."
            )

        return DynamoDbApprovalStore(
            table_name=table_name,
            region_name=resolve(config, "region_name", "ABT_APPROVALS_DYNAMODB_REGION"),
            endpoint_url=resolve(config, "endpoint_url", "ABT_APPROVALS_DYNAMODB_ENDPOINT"),
        )


def _self_register() -> None:
    """Register this provider under the ``'dynamodb'`` backend name.

    Called at module import.  Safe to re-import — guards with an ``in`` check
    so duplicate registration is a no-op.
    """
    from abt.infra.approvals.store import (
        APPROVAL_STORE_PROVIDERS,
        register_approval_store_provider,
    )

    if "dynamodb" not in APPROVAL_STORE_PROVIDERS:
        register_approval_store_provider("dynamodb", DynamoDbApprovalStoreProvider)


_self_register()


__all__ = [
    "DynamoDbApprovalStore",
    "DynamoDbApprovalStoreProvider",
    "required_table_schema",
]
