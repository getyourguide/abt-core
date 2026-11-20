"""Manifest JSON I/O."""

from __future__ import annotations

from pathlib import Path

import orjson

from abt.artifacts.models import SCHEMA_VERSION, WritableManifest
from abt.exceptions import ManifestError
from abt.infra.io.atomic_write import atomic_write_bytes
from abt.infra.io.private_files import PRIVATE_FILE_MODE, ensure_private_dir


def load_manifest(manifest_path: Path) -> WritableManifest:
    """Deserialise a previously compiled manifest from ``manifest_path``.

    Uses :func:`orjson.loads` for the JSON parse, then :meth:`~pydantic.BaseModel.model_validate`
    so validation stays identical to :meth:`~pydantic.BaseModel.model_validate_json` while avoiding
    a second full parse in the hot path. A manifest from another schema version is rejected
    (it would load with defaults in place of its project config).
    """
    data = orjson.loads(manifest_path.read_bytes())
    meta = data.get("metadata") if isinstance(data, dict) else None
    found = meta.get("schema_version") if isinstance(meta, dict) else None
    if found != SCHEMA_VERSION:
        raise ManifestError(
            f"{manifest_path} is manifest schema {found or 'unknown'}; this abt reads {SCHEMA_VERSION}. "
            "Recompile it with this abt (`abt compile`).",
            code="E_MANIFEST_SCHEMA",
        )
    return WritableManifest.model_validate(data)


def write_manifest(manifest: WritableManifest, output_path: Path) -> Path:
    """Serialise the manifest to ``output_path`` as indented JSON (2-space, UTF-8).

    Atomic: overlapping ``abt watch`` dispatches share ``target/manifest.json``, and a reader
    must never see it truncated mid-write. Owner-only, with its directory: it holds the complete prompts and every
    resolved context body, the same data as the (also private) partial-parse cache.
    """
    payload = manifest.model_dump(mode="json")
    ensure_private_dir(output_path.parent)
    atomic_write_bytes(
        output_path,
        orjson.dumps(payload, option=orjson.OPT_INDENT_2, default=lambda o: str(o)),
        mode=PRIVATE_FILE_MODE,
    )
    return output_path
