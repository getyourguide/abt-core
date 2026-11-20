"""Manifest uploaders — pluggable backends symmetric with loom loaders."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.log import get_logger

logger = get_logger(__name__)


class LocalManifestUploader:
    """Write manifest to local filesystem."""

    def upload(self, payload: bytes, config: dict[str, Any]) -> str:
        path = Path(config["path"]).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        logger.info("Published manifest to %s", path)
        return str(path)


class S3ManifestUploader:
    """Upload manifest to S3."""

    def upload(self, payload: bytes, config: dict[str, Any]) -> str:
        import boto3

        bucket = config["bucket"]
        key = config["key"]
        region = config.get("region_name")
        client = boto3.client("s3", region_name=region) if region else boto3.client("s3")
        client.put_object(Bucket=bucket, Key=key, Body=payload, ContentType="application/json")
        dest = f"s3://{bucket}/{key}"
        logger.info("Published manifest to %s", dest)
        return dest


class HttpManifestUploader:
    """Upload manifest via HTTP PUT/POST."""

    def upload(self, payload: bytes, config: dict[str, Any]) -> str:
        import urllib.error
        import urllib.request

        from abt.infra.http_redirect import urlopen_same_origin_headers

        url = config["url"]
        method = config.get("method", "PUT")
        headers = dict(config.get("headers", {}))
        headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)  # noqa: S310
        try:
            urlopen_same_origin_headers(req, timeout=30)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} uploading manifest to {url}") from exc
        logger.info("Published manifest to %s", url)
        return url


UPLOADER_REGISTRY: dict[str, type] = {
    "local": LocalManifestUploader,
    "s3": S3ManifestUploader,
    "http": HttpManifestUploader,
}
