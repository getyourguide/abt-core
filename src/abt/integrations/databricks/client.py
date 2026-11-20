"""Shared Databricks WorkspaceClient and credential resolution."""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlparse

from abt.integrations._credentials import require_https, resolve_credentials
from abt.integrations._resilience import IntegrationError, integration_error_from_http_status


def _normalize_host(host: str) -> str:
    text = host.strip().rstrip("/").lower()
    if "://" in text:
        parsed = urlparse(text)
        if parsed.netloc:
            return parsed.netloc.lower()
    return text.removeprefix("https://").removeprefix("http://").split("/", 1)[0]


def _host_from_credentials(creds: dict[str, str]) -> str:
    """Return normalised host from explicit credentials only (no env fallback for matching)."""
    return _normalize_host(str(creds.get("host", "") or ""))


def list_databricks_credential_namespaces() -> list[str]:
    """Return credential namespace keys that look like Databricks workspaces."""
    try:
        from abt.runtime_context import get_profile

        profile = get_profile()
    except RuntimeError:
        return ["databricks"]
    creds_root = getattr(profile, "_credentials", None) or {}
    if not isinstance(creds_root, dict):
        return ["databricks"]
    names = [str(k) for k in creds_root if str(k).startswith("databricks")]
    return names or ["databricks"]


def resolve_credentials_for_host(host: str | None) -> dict[str, str]:
    """Pick the credentials namespace whose host matches *host* (or default)."""
    if not host:
        return resolve_credentials(None, "databricks")
    target = _normalize_host(host)
    try:
        from abt.runtime_context import get_profile

        profile = get_profile()
    except RuntimeError:
        return resolve_credentials(None, "databricks")

    matched: dict[str, str] | None = None
    for namespace in list_databricks_credential_namespaces():
        creds = profile.get_credentials(namespace)
        cred_host = _host_from_credentials(creds)
        if cred_host and cred_host == target:
            return creds
        if namespace == "databricks" and matched is None:
            matched = creds
    return matched or resolve_credentials(None, "databricks")


# Non-token `databricks-sdk` Config/WorkspaceClient auth fields. Presence of any of these means
# an alternative/federated auth mode (OAuth M2M, Azure AD, GCP, generic OIDC token federation,
# a named CLI profile, ...) is configured, so a static `token` is not required.
# See: https://docs.databricks.com/en/dev-tools/auth/unified-auth.html
_DATABRICKS_AUTH_FIELDS = frozenset(
    {
        "client_id",
        "client_secret",
        "azure_client_id",
        "azure_client_secret",
        "azure_tenant_id",
        "azure_use_msi",
        "google_credentials",
        "google_service_account",
        "oauth_token",
        "token_audience",
        "oidc_token_env",
        "oidc_token_filepath",
        "auth_type",
        "profile",
        "username",
        "password",
    }
)


def require_host(creds: dict[str, str], *, context: str) -> str:
    host = str(creds.get("host", "") or os.environ.get("DATABRICKS_HOST", "")).strip().rstrip("/")
    if not host:
        raise ValueError(
            f"{context}: credentials must include 'host'. "
            "Add a 'databricks' namespace under credentials: in profiles.yaml "
            "(or set DATABRICKS_HOST)."
        )
    return require_https(host, context=f"{context}: credentials.databricks.host")


def resolve_auth_kwargs(creds: dict[str, str]) -> dict[str, str]:
    """Return the subset of *creds* to forward as explicit WorkspaceClient auth kwargs.

    Falls back to a PAT (`token` in *creds*, then `DATABRICKS_TOKEN`) only when no
    alternative auth mode is explicitly configured, so PAT-based setups keep working
    unchanged. Returns an empty dict when neither is present rather than raising —
    `WorkspaceClient` performs its own unified-auth resolution (env vars it reads
    itself, `~/.databrickscfg`, cloud metadata service, ...), which abt cannot see
    or replicate from a static credentials dict.
    """
    kwargs = {k: v for k, v in creds.items() if k in _DATABRICKS_AUTH_FIELDS and v not in (None, "")}
    token = str(creds.get("token", "") or "").strip()
    if not token and not kwargs:
        token = os.environ.get("DATABRICKS_TOKEN", "").strip()
    if token:
        kwargs["token"] = token
    return kwargs


def get_databricks_host(credentials: dict[str, str] | None = None) -> str:
    creds = resolve_credentials(credentials, "databricks")
    return require_host(creds, context="databricks")


def get_databricks_client(
    credentials: dict[str, str] | None = None,
    *,
    workspace_host: str | None = None,
) -> Any:
    try:
        from databricks.sdk import WorkspaceClient
        from databricks.sdk.config import Config
    except ImportError as exc:
        raise ImportError(
            "Databricks integration requires the 'databricks-sdk' package. "
            "Install with: uv pip install 'abt-core[databricks] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
    if credentials is None and workspace_host:
        credentials = resolve_credentials_for_host(workspace_host)
    creds = resolve_credentials(credentials, "databricks")
    host = require_host(creds, context="databricks")
    auth_kwargs = resolve_auth_kwargs(creds)
    # WorkspaceClient.__init__ only accepts a fixed, explicit set of kwargs and does not
    # forward unrecognized ones to Config -- fields like oidc_token_filepath/oidc_token_env
    # (OIDC/workload-identity federation) exist on Config but aren't in WorkspaceClient's own
    # signature, so passing them directly raises "unexpected keyword argument". Building the
    # Config ourselves covers every field in _DATABRICKS_AUTH_FIELDS uniformly.
    return WorkspaceClient(config=Config(host=host, **auth_kwargs))


# The SDK appends its whole Config (host, account and workspace ids, auth type) to auth failures;
# none of it helps the model and it would end up in chat replies.
_CONFIG_DUMP = re.compile(r"\.?\s*Config: host=.*\Z", re.DOTALL)

_NOT_RETRYABLE = " Retrying will not help."


def format_databricks_error(exc: Any, *, context: str) -> str:
    """Normalize Databricks SDK errors for agent-facing tool output."""
    message = _CONFIG_DUMP.sub("", str(exc)).strip() or "unknown"
    error_code = getattr(exc, "error_code", None) or getattr(exc, "code", None)
    if error_code:
        return f"{context}: [{error_code}] {message}"
    return f"{context}: {message}"


# SDK 0.162 raises one class per HTTP status family and leaves the status itself off the exception, so the
# class name is the only place it survives. The names are the SDK's own root classes in errors.platform.
_STATUS_BY_ERROR_CLASS = {
    "BadRequest": 400,
    "Unauthenticated": 401,
    "PermissionDenied": 403,
    "NotFound": 404,
    "ResourceConflict": 409,
    "TooManyRequests": 429,
    "InternalError": 500,
    "TemporarilyUnavailable": 503,
    "DeadlineExceeded": 504,
}


def _http_status(exc: Any) -> int | None:
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    for cls in type(exc).__mro__:
        if cls.__name__ in _STATUS_BY_ERROR_CLASS:
            return _STATUS_BY_ERROR_CLASS[cls.__name__]
    return None


def _status_hint(status_code: int, message: str, error_code: str | None) -> str | None:
    """Steer the model after a 4xx: which side is wrong, and that repeating the call will not fix it."""
    if status_code == 401 or "invalid access token" in message.lower():
        return "The Databricks credential was rejected (expired or invalid); it needs refreshing." + _NOT_RETRYABLE
    if status_code == 403:
        return (
            "The credential is valid but not allowed to do this; "
            "databricks_permissions_get shows who can access the resource." + _NOT_RETRYABLE
        )
    if status_code == 400 and error_code == "INVALID_PARAMETER_VALUE":
        return (
            "An argument was rejected. Ids come from the list tools (databricks_warehouse_list, "
            "databricks_job_runs_list, databricks_query_history_list), so look the id up instead of guessing."
        )
    if status_code == 404:
        return "Nothing exists with that id; check it against the matching list tool or the URL it came from."
    return None


def call_databricks(context: str, fn: Any) -> Any:
    """Run an SDK call and map failures to :class:`IntegrationError`."""
    try:
        return fn()
    except ValueError:
        raise
    except Exception as exc:
        if exc.__class__.__module__.startswith("databricks.sdk.errors"):
            status_code = _http_status(exc)
            message = format_databricks_error(exc, context=context)
            if status_code is not None:
                raise integration_error_from_http_status(
                    message,
                    int(status_code),
                    hint=_status_hint(int(status_code), message, getattr(exc, "error_code", None)),
                ) from exc
            raise IntegrationError(message, retryable=False) from exc
        raise
