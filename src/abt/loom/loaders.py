"""Manifest loaders — pluggable backends for fetching upstream manifests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from abt.log import get_logger

logger = get_logger(__name__)


class LocalManifestLoader:
    """Load manifest from local filesystem path."""

    def load(self, config: dict[str, Any]) -> dict[str, Any]:
        path = Path(config["path"]).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Upstream manifest not found: {path}")
        text = path.read_text(encoding="utf-8")
        return json.loads(text)


class S3ManifestLoader:
    """Load manifest from S3."""

    def load(self, config: dict[str, Any]) -> dict[str, Any]:
        import boto3

        bucket = config["bucket"]
        key = config["key"]
        region = config.get("region_name")
        client = boto3.client("s3", region_name=region) if region else boto3.client("s3")
        response = client.get_object(Bucket=bucket, Key=key)
        text = response["Body"].read().decode("utf-8")
        return json.loads(text)


class HttpManifestLoader:
    """Load manifest from HTTP(S) URL."""

    def load(self, config: dict[str, Any]) -> dict[str, Any]:
        import urllib.request

        from abt.infra.http_redirect import urlopen_same_origin_headers

        url = config["url"]
        headers = config.get("headers", {})
        req = urllib.request.Request(url, headers=headers)  # noqa: S310
        with urlopen_same_origin_headers(req, timeout=30) as resp:
            text = resp.read().decode("utf-8")
        return json.loads(text)


LOADER_REGISTRY: dict[str, type] = {
    "local": LocalManifestLoader,
    "s3": S3ManifestLoader,
    "http": HttpManifestLoader,
}


def load_manifest_data(source: str | Any, *, project_root: Path | None = None) -> dict[str, Any]:
    """Load manifest data from a source (string path or ManifestSource object)."""
    if isinstance(source, str):
        path = Path(source).expanduser()
        if not path.is_absolute() and project_root:
            loom_dir = project_root
            path = (loom_dir / source).resolve()
        loader = LocalManifestLoader()
        return loader.load({"path": str(path)})

    from abt.loom.schema import ManifestSource

    if isinstance(source, ManifestSource):
        loader_cls = LOADER_REGISTRY.get(source.type)
        if loader_cls is None:
            raise ValueError(
                f"Unknown manifest source type '{source.type}'. Available: {sorted(LOADER_REGISTRY.keys())}"
            )
        loader = loader_cls()
        return loader.load(source.config)

    raise TypeError(f"Invalid manifest source: {type(source).__name__}")
