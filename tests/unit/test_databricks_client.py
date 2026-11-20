"""Tests for ``abt.integrations.databricks.client`` auth resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.integrations.databricks.client import (
    _DATABRICKS_AUTH_FIELDS,
    get_databricks_client,
    require_host,
    resolve_auth_kwargs,
)

_DOCS_PATH = Path(__file__).parents[2] / "docs" / "reference" / "databricks-tools.md"


def test_docs_list_every_supported_auth_field() -> None:
    """Guards against the docs' auth-field list drifting from the actual allow-list."""
    docs_text = _DOCS_PATH.read_text()
    missing = [field for field in _DATABRICKS_AUTH_FIELDS if f"`{field}`" not in docs_text]
    assert not missing, f"docs/reference/databricks-tools.md is missing auth fields: {missing}"


def test_require_host_from_creds() -> None:
    assert require_host({"host": "https://acme.cloud.databricks.com/"}, context="databricks") == (
        "https://acme.cloud.databricks.com"
    )


def test_require_host_missing_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    with pytest.raises(ValueError, match="must include 'host'"):
        require_host({}, context="databricks")


def test_resolve_auth_kwargs_token_only() -> None:
    assert resolve_auth_kwargs({"token": "abc"}) == {"token": "abc"}


def test_resolve_auth_kwargs_token_env_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABRICKS_TOKEN", "env-token")
    assert resolve_auth_kwargs({}) == {"token": "env-token"}


def test_resolve_auth_kwargs_oauth_m2m_no_token_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    creds = {"client_id": "abt-agent-sp", "client_secret": "shh"}
    assert resolve_auth_kwargs(creds) == creds


def test_resolve_auth_kwargs_passes_through_explicit_token_alongside_alt_auth() -> None:
    creds = {"token": "pat-token", "client_id": "sp", "client_secret": "shh"}
    kwargs = resolve_auth_kwargs(creds)
    assert kwargs == {"token": "pat-token", "client_id": "sp", "client_secret": "shh"}


def test_resolve_auth_kwargs_drops_unrecognized_keys() -> None:
    creds = {"client_id": "sp", "client_secret": "shh", "totally_bogus_key": "y"}
    kwargs = resolve_auth_kwargs(creds)
    assert "totally_bogus_key" not in kwargs


def test_resolve_auth_kwargs_drops_blank_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unresolved template (e.g. `client_secret: ""`) must not leak through as a blank kwarg."""
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    creds = {"client_id": "sp", "client_secret": "", "token": None}
    assert resolve_auth_kwargs(creds) == {"client_id": "sp"}


def test_resolve_auth_kwargs_preserves_false_boolean() -> None:
    creds = {"azure_use_msi": False, "client_id": "sp", "client_secret": "shh"}
    kwargs = resolve_auth_kwargs(creds)
    assert kwargs["azure_use_msi"] is False


def test_resolve_auth_kwargs_no_explicit_auth_returns_empty_for_sdk_ambient_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No token/alt-auth in creds and no DATABRICKS_TOKEN env: don't raise.

    Real-world case: a service principal configured entirely via `DATABRICKS_CLIENT_ID`/
    `DATABRICKS_CLIENT_SECRET` env vars, `~/.databrickscfg`, or a cloud metadata service —
    none of which abt can see from the resolved credentials dict, but which
    `WorkspaceClient(host=...)` resolves on its own. abt must not block this by requiring
    something be present, or WorkspaceClient itself will surface its own auth error later.
    """
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    assert resolve_auth_kwargs({}) == {}


class _FakeConfig:
    """Stand-in for databricks.sdk.config.Config that just records kwargs.

    The real Config.__init__ eagerly resolves host metadata over the network
    (_resolve_host_metadata/init_auth), so tests must fake it too, not just
    WorkspaceClient, or they hang trying to reach a fake host.
    """

    def __init__(self, **kwargs: object) -> None:
        self.token = None
        self.__dict__.update(kwargs)


def _patch_workspace_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}

    class FakeWorkspaceClient:
        def __init__(self, *, config: object) -> None:
            captured["config"] = config

    monkeypatch.setattr("databricks.sdk.config.Config", _FakeConfig)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", FakeWorkspaceClient)
    return captured


def test_get_databricks_client_builds_with_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_workspace_client(monkeypatch)
    get_databricks_client({"host": "https://acme.cloud.databricks.com", "token": "abc"})
    config = captured["config"]
    assert config.host == "https://acme.cloud.databricks.com"
    assert config.token == "abc"


def test_get_databricks_client_builds_with_oauth_m2m(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _patch_workspace_client(monkeypatch)
    get_databricks_client(
        {
            "host": "https://acme.cloud.databricks.com",
            "client_id": "abt-agent-sp",
            "client_secret": "shh",
        }
    )
    config = captured["config"]
    assert config.host == "https://acme.cloud.databricks.com"
    assert config.client_id == "abt-agent-sp"
    assert config.client_secret == "shh"
    assert not config.token


def test_get_databricks_client_builds_with_oidc_token_federation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression test: oidc_token_filepath is a Config-only field, not a WorkspaceClient kwarg."""
    captured = _patch_workspace_client(monkeypatch)
    get_databricks_client(
        {
            "host": "https://acme.cloud.databricks.com",
            "client_id": "abt-agent-sp",
            "oidc_token_filepath": "/var/run/secrets/serviceauth/serviceaccount/token",
        }
    )
    config = captured["config"]
    assert config.host == "https://acme.cloud.databricks.com"
    assert config.client_id == "abt-agent-sp"
    assert config.oidc_token_filepath == "/var/run/secrets/serviceauth/serviceaccount/token"


def test_get_databricks_client_host_only_defers_to_sdk_ambient_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABRICKS_TOKEN", raising=False)
    captured = _patch_workspace_client(monkeypatch)
    get_databricks_client({"host": "https://acme.cloud.databricks.com"})
    config = captured["config"]
    assert config.host == "https://acme.cloud.databricks.com"


def test_error_text_drops_the_sdk_config_dump() -> None:
    """Regression: auth failures carried host, account id and workspace id into the model's reply."""
    from abt.integrations.databricks.client import format_databricks_error

    raw = (
        "Invalid access token. [ReqId: 1234]. Config: host=https://dbc-x.cloud.databricks.com, "
        "account_id=acc-1, workspace_id=42, auth_type=pat"
    )
    text = format_databricks_error(Exception(raw), context="jobs.get(1)")

    assert text == "jobs.get(1): Invalid access token. [ReqId: 1234]"
    assert "account_id" not in text


@pytest.mark.parametrize(
    ("status_code", "message", "expected"),
    [
        (403, "Invalid access token.", "credential was rejected"),
        (401, "Unauthenticated", "credential was rejected"),
        (403, "User has no CAN_VIEW on job 1", "databricks_permissions_get"),
        (404, "job 1 does not exist", "list tool"),
        (400, "placeholder is not a valid endpoint id.", "databricks_warehouse_list"),
    ],
)
def test_call_databricks_steers_by_status(status_code: int, message: str, expected: str) -> None:
    from databricks.sdk.errors import platform

    from abt.integrations._resilience import IntegrationError, format_integration_error
    from abt.integrations.databricks.client import call_databricks

    error_type = {
        400: platform.InvalidParameterValue,
        401: platform.Unauthenticated,
        403: platform.PermissionDenied,
        404: platform.NotFound,
    }[status_code]

    def _fail():
        raise error_type(message, error_code="INVALID_PARAMETER_VALUE" if status_code == 400 else None)

    with pytest.raises(IntegrationError) as caught:
        call_databricks("jobs.get(1)", _fail)

    text = format_integration_error(caught.value)
    assert expected in text
    if status_code in (401, 403):
        assert "Retrying will not help" in text


def test_config_dump_removal_keeps_other_text_that_mentions_config() -> None:
    """Only the SDK's trailing ``Config: host=...`` dump goes; an error about a cluster's Config keeps its cause."""
    from abt.integrations.databricks.client import format_databricks_error

    text = format_databricks_error(
        Exception("Invalid Cluster Config: spark_version is required"), context="clusters.create"
    )
    assert text == "clusters.create: Invalid Cluster Config: spark_version is required"


def test_400_without_a_bad_parameter_code_gets_no_id_hint() -> None:
    """A cluster in the wrong state is a 400 too; telling the model to look up ids would mislead it."""
    from databricks.sdk.errors import platform

    from abt.integrations._resilience import IntegrationError
    from abt.integrations.databricks.client import call_databricks

    def _fail():
        raise platform.BadRequest("Cluster is in an invalid state", error_code="INVALID_STATE")

    with pytest.raises(IntegrationError) as caught:
        call_databricks("clusters.start(c1)", _fail)
    assert caught.value.hint is None


@pytest.mark.parametrize("host", ["http://acme.cloud.databricks.com", "HTTP://acme.cloud.databricks.com/"])
def test_require_host_refuses_plain_http(host: str) -> None:
    with pytest.raises(ValueError, match="must use https"):
        require_host({"host": host}, context="databricks")


@pytest.mark.parametrize(
    "host", ["acme.cloud.databricks.com", "https://acme.cloud.databricks.com", "http://localhost:8080"]
)
def test_require_host_accepts_https_bare_hosts_and_loopback(host: str) -> None:
    assert require_host({"host": host}, context="databricks") == host
