"""Built-in handlers shipped with abt-core.

These are auto-registered and available without placing files in ``handlers/``.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from abt.log import get_logger
from abt.sdk import Handler

__all__ = [
    "BUILTIN_HANDLER_CLASSES",
    "UploadArtifacts",
]

logger = get_logger(__name__)


_KEY_TEMPLATE_VARS = frozenset({"project", "agent", "source_key", "run_id", "timestamp", "date"})
_DEFAULT_UPLOAD_KEY = "{project}/{agent}/{run_id}"


def _unknown_key_placeholders(key: str) -> list[str]:
    return sorted(set(re.findall(r"\{(\w+)\}", key)) - _KEY_TEMPLATE_VARS)


class UploadArtifacts(Handler):
    """Upload run artifacts to a remote or local destination.

    Supports S3 and local-copy types. The ``key`` parameter uses single-brace
    placeholders resolved at runtime from context variables:

    - ``{project}`` — project name
    - ``{agent}`` — head agent name
    - ``{source_key}`` — first source thread key (e.g. ``slack/C0MOCK00002/1234.5678``)
    - ``{run_id}`` — unique run ID
    - ``{timestamp}`` — ISO datetime
    - ``{date}`` — YYYY-MM-DD

    Example workflow YAML::

        on_success:
          - UploadArtifacts:
              type: s3
              bucket: abt-run-results
              key: "{project}/{agent}/{source_key}/{timestamp}"
              include:
                - run_results.json
                - dag_summary.json
    """

    timeout_seconds: ClassVar[float | None] = 60.0
    fail_silent: ClassVar[bool] = True

    @classmethod
    def validate_kwargs(cls, kwargs: dict[str, Any]) -> None:
        # Runs at compile (via validate_use_site) and at construction. An unknown placeholder would
        # otherwise upload to a literal ``{...}`` path segment.
        key = kwargs.get("key", _DEFAULT_UPLOAD_KEY)
        if not isinstance(key, str):
            raise ValueError(f"key must be a string, got {type(key).__name__}")
        unknown = _unknown_key_placeholders(key)
        if unknown:
            raise ValueError(
                f"unknown key placeholder(s) {', '.join('{' + v + '}' for v in unknown)}. "
                f"Supported: {', '.join('{' + v + '}' for v in sorted(_KEY_TEMPLATE_VARS))}"
            )

    def __init__(
        self,
        *,
        type: str = "local",
        bucket: str = "",
        region: str = "",
        key: str = _DEFAULT_UPLOAD_KEY,
        destination: str = "",
        include: list[str] | None = None,
    ) -> None:
        self.type = type
        self.bucket = bucket
        self.region = region or os.environ.get("AWS_DEFAULT_REGION", "")
        self.validate_kwargs({"key": key})
        self.key_template = key
        self.destination = destination
        self.include = include

    def run(self, **context: Any) -> None:
        run_results_dir = context.get("run_results_dir")
        if not run_results_dir:
            raise RuntimeError("UploadArtifacts: no run_results_dir in handler context")

        results_path = Path(run_results_dir)
        results_path = self._resolve_actual_results_path(results_path)
        if results_path is None:
            raise FileNotFoundError(
                f"UploadArtifacts: no run_results directory found at {run_results_dir} (or matching prefix)"
            )

        resolved_key = self._resolve_key(context)
        files = self._collect_files(results_path)
        if not files:
            raise FileNotFoundError(
                f"UploadArtifacts: no matching files in {results_path} (include={self.include or 'all'})"
            )

        match self.type:
            case "s3":
                self._upload_s3(files, resolved_key)
            case "local":
                self._copy_local(files, resolved_key, results_path)
            case _:
                raise ValueError(f"UploadArtifacts: unknown type '{self.type}'. Supported: s3, local")

    def _resolve_key(self, context: dict[str, Any]) -> str:
        source_keys = context.get("source_thread_keys") or []
        source_key = source_keys[0] if source_keys else "unknown"
        now = datetime.now(UTC)
        template_vars = {
            "project": self._sanitize_segment(context.get("project_name", "unknown")),
            "agent": self._sanitize_segment(context.get("agent_name", "unknown")),
            "source_key": "/".join(s for s in source_key.split(":") if s),
            "run_id": self._sanitize_segment(context.get("run_id", "unknown")),
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
        }
        key = self.key_template
        for var_name, var_value in template_vars.items():
            key = key.replace("{" + var_name + "}", str(var_value))
        return key

    @staticmethod
    def _resolve_actual_results_path(results_path: Path) -> Path | None:
        """Find the actual results directory, handling the workflow/agent path mismatch.

        Workflow hooks receive ``target/run_results/<wf_run_id>/`` but artifacts
        are written to ``target/run_results/<wf_run_id>_t1_<agent>/``. When the
        direct path doesn't exist, search sibling dirs with matching prefix.
        """
        if results_path.is_dir():
            return results_path
        parent = results_path.parent
        if not parent.is_dir():
            return None
        prefix = results_path.name
        for sibling in parent.iterdir():
            if sibling.is_dir() and sibling.name.startswith(prefix):
                return sibling
        return None

    @staticmethod
    def _sanitize_segment(value: str) -> str:
        """Remove path traversal and unsafe chars from a single path segment."""
        return value.replace("..", "").replace("/", "_").replace("\\", "_").strip(".")

    def _collect_files(self, results_path: Path) -> list[Path]:
        if self.include:
            resolved_base = results_path.resolve()
            files = []
            for pattern in self.include:
                if ".." in pattern:
                    logger.warning("UploadArtifacts: skipping unsafe include pattern '%s'", pattern)
                    continue
                found = list(results_path.glob(pattern))
                files.extend(f for f in found if f.is_file() and resolved_base in f.resolve().parents)
            return files
        return [f for f in results_path.iterdir() if f.is_file()]

    def _upload_s3(self, files: list[Path], key_prefix: str) -> None:
        try:
            import boto3
            from botocore.exceptions import ClientError, EndpointConnectionError
        except ModuleNotFoundError:
            raise ValueError("UploadArtifacts: type=s3 requires boto3. Install with: pip install boto3") from None

        from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

        if not self.bucket:
            raise ValueError("UploadArtifacts: 'bucket' required for s3 type")

        session_kwargs: dict[str, str] = {}
        if self.region:
            session_kwargs["region_name"] = self.region
        s3 = boto3.client("s3", **session_kwargs)

        @retry(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=1, min=1, max=10),
            retry=retry_if_exception_type((ClientError, EndpointConnectionError)),
            reraise=True,
        )
        def _upload_with_retry(local_path: str, bucket: str, s3_key: str) -> None:
            s3.upload_file(local_path, bucket, s3_key)

        for file_path in files:
            s3_key = f"{key_prefix}/{file_path.name}"
            _upload_with_retry(str(file_path), self.bucket, s3_key)
            logger.info("UploadArtifacts: uploaded %s → s3://%s/%s", file_path.name, self.bucket, s3_key)

    def _copy_local(self, files: list[Path], key_prefix: str, results_path: Path) -> None:
        # results_path is <project>/target/run_results/<run>; documented destinations are project-relative.
        dest_base = Path(self.destination or "target/artifacts")
        if not dest_base.is_absolute():
            dest_base = results_path.parents[2] / dest_base
        _dest_str = str(dest_base)
        if _dest_str.startswith(tempfile.gettempdir()) or "agent-factory-" in _dest_str:
            logger.warning(
                "UploadArtifacts: local type writing to temp workspace (%s). "
                "With --stateless, use type=s3 or set an absolute 'destination' path.",
                dest_base,
            )
        dest_dir = dest_base / key_prefix
        dest_dir.mkdir(parents=True, exist_ok=True)
        for file_path in files:
            dest_file = dest_dir / file_path.name
            shutil.copy2(file_path, dest_file)
            logger.info("UploadArtifacts: copied %s → %s", file_path.name, dest_file)


BUILTIN_HANDLER_CLASSES: list[type[Handler]] = [
    UploadArtifacts,
]
