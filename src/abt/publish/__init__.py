"""abt publish — push compiled manifests to remote targets for cross-project consumption."""

from __future__ import annotations

from abt.publish.config import PublishConfig, PublishTarget
from abt.publish.strip import strip_manifest_for_publish
from abt.publish.uploaders import UPLOADER_REGISTRY

__all__ = [
    "UPLOADER_REGISTRY",
    "PublishConfig",
    "PublishTarget",
    "strip_manifest_for_publish",
]
