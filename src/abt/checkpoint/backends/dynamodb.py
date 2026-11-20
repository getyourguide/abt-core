"""DynamoDB checkpoint backend (requires ``abt-core[checkpoint-dynamodb]``).

Thin adapter over the AWS-maintained
`langgraph-checkpoint-aws <https://pypi.org/project/langgraph-checkpoint-aws/>`_
package.  Given the name of **one** pre-provisioned DynamoDB table it returns
a ``DynamoDBSaver`` that implements both the sync and async
``BaseCheckpointSaver`` protocols — internally the async methods are
``run_in_executor`` wrappers around the blocking boto3 calls, but this is
invisible to LangGraph's ``astream`` and is exactly the pattern we would
otherwise have to hand-roll against the community ``DynamoDBSaver``.

Why this backend exists
-----------------------
DynamoDB is the AWS-native fit for spiky, multi-instance deployments
(Lambda, ECS, Fargate): it has no persistent connections to pool, no VPC
requirement, IAM-native authentication, and per-request pricing that matches
bursty traffic.  Unlike the Bedrock AgentCore backend, the AWS
``DynamoDBSaver`` does not suffer from ``langchain-aws#837`` — interrupt /
resume with approvals works correctly because pending ``tool_calls`` are
persisted inside the same unified table as the checkpoint itself.

Why ``langgraph-checkpoint-aws`` (not ``langgraph-checkpoint-dynamodb``)?
------------------------------------------------------------------------
The community ``langgraph-checkpoint-dynamodb`` package pinned at 0.1.0 on
PyPI (Dec 2024, single release) requires **two** tables, implements only
the sync checkpoint protocol (LangGraph's ``astream`` calls the async
variants → ``NotImplementedError``), and hard-codes attribute names across
both tables.

The AWS-maintained ``langgraph-checkpoint-aws`` package is actively
developed, implements the full async checkpointer protocol (via
``run_in_executor`` under the hood), uses a **single unified table**, and
adds three features the community package lacks:

    1. Built-in DynamoDB TTL (``ttl_seconds``) for automatic GC.
    2. Optional checkpoint compression.
    3. Optional S3 offloading for checkpoints > 350 KB (DynamoDB's
       per-item limit) — pass ``s3_offload_config={"bucket_name": ...}``.

Schema constraint
-----------------
Attribute names inside the unified table (``PK``, ``SK``, ``ttl``) are
string literals inside ``langgraph_checkpoint_aws`` — they **cannot** be
renamed through this wrapper.  Use :func:`required_tables_schema` to obtain
the exact ``create_table`` payload your deployer needs.

Install::

    uv pip install 'abt-core[checkpoint-dynamodb] @ git+https://github.com/getyourguide/abt-core.git'
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any


def required_tables_schema(
    *,
    table_name: str = "abt-checkpoints",
    billing_mode: str = "PAY_PER_REQUEST",
    ttl_attribute: str = "ttl",
) -> dict[str, dict[str, Any]]:
    """Return the provisioning payloads the upstream saver expects.

    ``langgraph-checkpoint-aws`` uses a single unified table keyed by ``PK``/``SK``. Attribute names are **not
    customisable** — they are hard-coded inside the upstream library.

    The returned mapping has two sibling keys, each aligned with exactly
    one boto3 client method so callers can splat them directly — no
    filtering, no pruning:

    - ``"checkpoints"`` → payload for
      ``boto3.client('dynamodb').create_table(**schema["checkpoints"])``.
      (Deliberately omits ``TimeToLiveSpecification`` because the DynamoDB
      ``CreateTable`` API rejects that key — TTL is configured separately
      below.)
    - ``"time_to_live"`` → payload for
      ``boto3.client('dynamodb').update_time_to_live(**schema["time_to_live"])``,
      which must be called *after* the table is active.  Skip this call if
      you're not using ``ttl_seconds`` — the saver writes the ``ttl``
      attribute regardless, but without TTL enabled DynamoDB never GCs it.
    """
    return {
        "checkpoints": {
            "TableName": table_name,
            "KeySchema": [
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            "AttributeDefinitions": [
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            "BillingMode": billing_mode,
        },
        "time_to_live": {
            "TableName": table_name,
            "TimeToLiveSpecification": {
                "AttributeName": ttl_attribute,
                "Enabled": True,
            },
        },
    }


class DynamoDbBackend:
    """Persistent backend using ``DynamoDBSaver`` from ``langgraph-checkpoint-aws``.

    Config keys (all overridable via environment variables):

    - ``table_name`` — required.  Env:
      ``ABT_CHECKPOINT_DYNAMODB_TABLE``.  Single unified table backing every
      thread's checkpoints, writes, and metadata.
    - ``region_name`` — AWS region.  Env:
      ``ABT_CHECKPOINT_DYNAMODB_REGION`` (falls back to boto3's default chain
      → ``AWS_REGION`` / ``AWS_DEFAULT_REGION``).
    - ``endpoint_url`` — custom endpoint for DynamoDB Local / moto.  Env:
      ``ABT_CHECKPOINT_DYNAMODB_ENDPOINT``.
    - ``ttl_seconds`` — optional integer seconds; when set, every saved row
      gets an ``ttl`` epoch attribute and DynamoDB auto-expires the item.
      Env: ``ABT_CHECKPOINT_DYNAMODB_TTL_SECONDS``.
    - ``enable_checkpoint_compression`` — optional bool; zstd-compress the
      checkpoint payload before write.  Env:
      ``ABT_CHECKPOINT_DYNAMODB_COMPRESSION`` (``1``/``true`` to enable).
    - ``s3_offload_config`` — optional dict, forwarded verbatim to the
      upstream ``S3OffloadConfigDict``.  Accepted keys:
      ``bucket_name`` (required), ``endpoint_url`` (optional), and
      ``key_prefix`` (optional — prepended to every S3 object so multiple
      apps can share a bucket).  When set, checkpoints larger than
      DynamoDB's 350 KB per-item limit are stored in S3 and the DynamoDB
      row only holds a pointer.

    LangGraph's async checkpointer interface (``aget_tuple`` / ``aput`` /
    ``aput_writes`` / ``alist``) is satisfied by ``langgraph-checkpoint-aws``
    via internal ``run_in_executor`` wrappers around the sync implementations;
    from our side it behaves like any other async saver.
    """

    def _resolve_config(
        self,
        spec_config: dict[str, Any],
    ) -> dict[str, Any]:
        def _str(key: str, env: str) -> str | None:
            raw = spec_config.get(key)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                raw = os.environ.get(env, "")
            val = str(raw).strip()
            return val or None

        def _int(key: str, env: str) -> int | None:
            raw = spec_config.get(key)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                raw = os.environ.get(env, "")
            val = str(raw).strip()
            if not val:
                return None
            try:
                return int(val)
            except ValueError as exc:
                raise ValueError(f"DynamoDB checkpoint config '{key}' must be an integer, got {val!r}") from exc

        def _bool(key: str, env: str) -> bool:
            raw = spec_config.get(key)
            if raw is None:
                raw = os.environ.get(env, "")
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() in {"1", "true", "yes", "on"}

        s3_offload = spec_config.get("s3_offload_config")
        if s3_offload is not None and not isinstance(s3_offload, dict):
            raise ValueError(
                f"DynamoDB checkpoint 's3_offload_config' must be a mapping, got {type(s3_offload).__name__}"
            )

        return {
            "table_name": _str("table_name", "ABT_CHECKPOINT_DYNAMODB_TABLE"),
            "region_name": _str("region_name", "ABT_CHECKPOINT_DYNAMODB_REGION"),
            "endpoint_url": _str("endpoint_url", "ABT_CHECKPOINT_DYNAMODB_ENDPOINT"),
            "ttl_seconds": _int("ttl_seconds", "ABT_CHECKPOINT_DYNAMODB_TTL_SECONDS"),
            "enable_checkpoint_compression": _bool(
                "enable_checkpoint_compression", "ABT_CHECKPOINT_DYNAMODB_COMPRESSION"
            ),
            "s3_offload_config": s3_offload,
        }

    @asynccontextmanager
    async def build(
        self,
        *,
        spec_config: dict[str, Any],
        workspace_dir: Path | None,
    ) -> AsyncIterator[Any]:
        del workspace_dir  # DynamoDB is remote — nothing to anchor locally.

        try:
            from langgraph_checkpoint_aws import DynamoDBSaver
        except ImportError as exc:
            raise RuntimeError(
                "DynamoDB checkpoint backend requires the 'checkpoint-dynamodb' "
                "extra. Install it with: uv pip install 'abt-core[checkpoint-dynamodb] @ git+https://github.com/getyourguide/abt-core.git'"
            ) from exc

        resolved = self._resolve_config(spec_config)
        if not resolved["table_name"]:
            raise ValueError(
                "DynamoDB checkpoint backend requires 'table_name'. Set it in "
                "checkpoint.config.table_name or export ABT_CHECKPOINT_DYNAMODB_TABLE."
            )

        # ``DynamoDBSaver`` builds its own boto3 client from ``session`` /
        # ``region_name`` / ``endpoint_url`` / ``boto_config``.  We forward
        # only the keys the upstream signature accepts, skipping any that
        # are ``None`` so defaults kick in.
        kwargs: dict[str, Any] = {"table_name": resolved["table_name"]}
        for key in ("region_name", "endpoint_url", "ttl_seconds", "s3_offload_config"):
            if resolved[key] is not None:
                kwargs[key] = resolved[key]
        if resolved["enable_checkpoint_compression"]:
            kwargs["enable_checkpoint_compression"] = True

        saver = DynamoDBSaver(**kwargs)
        try:
            yield saver
        finally:
            close = getattr(saver, "close", None)
            if callable(close):
                close()

    def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
        return {}


#: Singleton registered in the checkpoint registry.
dynamodb_backend = DynamoDbBackend()

__all__ = ["DynamoDbBackend", "dynamodb_backend", "required_tables_schema"]
