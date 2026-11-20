"""Download a single S3 object as UTF-8 text (compile-time context)."""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from functools import lru_cache
from typing import Any

# boto3 resolves credentials once, when the client is created, so the cache key has to change with them.
_CREDENTIAL_ENV = (
    "AWS_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SESSION_TOKEN",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)


def _credential_identity() -> str:
    # Hashed so credential values never sit in the cache key.
    joined = "\0".join(os.environ.get(name, "") for name in _CREDENTIAL_ENV)
    return hashlib.sha256(joined.encode()).hexdigest()


@lru_cache(maxsize=16)
def _s3_client(region_key: str, identity: str) -> Any:
    import boto3

    kwargs: dict[str, str] = {}
    if region_key:
        kwargs["region_name"] = region_key
    return boto3.client("s3", **kwargs)


def download_object(*, bucket: str, key: str, region: str | None = None) -> str:
    if not bucket.strip() or not key.strip():
        raise ValueError("S3 context requires bucket and key")
    rk = (region or "").strip()
    client = _s3_client(rk, _credential_identity())
    resp = client.get_object(Bucket=bucket.strip(), Key=key.strip())
    with closing(resp["Body"]) as stream:
        body = stream.read()
    return body.decode("utf-8")
