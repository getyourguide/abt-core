"""Tests for datadog_write — write path, --yes pinning, and denylist parity with reads."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from conftest import GOOD_CREDS, dispatch, find_submodule, load_datadog_tools, run, use_profile


@pytest.fixture(autouse=True)
def _load():
    load_datadog_tools()
    find_submodule("_spec.py").domain_spec.cache_clear()
    find_submodule("_spec.py").domain_names.cache_clear()


def _write(tools, **kwargs) -> str:
    return tools.datadog_write.invoke(kwargs)


@patch("abt.packages.cli_runner.run_capped")
def test_write_runs_write_command_with_yes_pinned(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    _write(tools, domain="metrics", command="submit", arguments=["--value=1.0"])

    argv = mock_run.call_args_list[-1].args[0]
    assert argv == ["pup", "--output", "json", "metrics", "submit", "--value=1.0", "--yes"]
    assert "--read-only" not in argv


@patch("abt.packages.cli_runner.run_capped")
def test_write_rejects_read_only_flag_smuggled_in_arguments(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--read-only is a pin managed by the tools themselves, not agent-controllable."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _write(tools, domain="metrics", command="submit", arguments=["--read-only"])

    assert "[ERROR]" in out
    assert "reserved" in out


@patch("abt.packages.cli_runner.run_capped")
def test_write_rejects_read_only_command(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _write(tools, domain="metrics", command="list")

    assert "[ERROR]" in out
    assert "datadog_read" in out


@patch("abt.packages.cli_runner.run_capped")
def test_write_wrong_command_lists_only_write_commands(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _write(tools, domain="metrics", command="")

    assert "metrics submit" in out
    assert "metrics list" not in out


@patch("abt.packages.cli_runner.run_capped")
def test_write_keeps_file_flag_that_create_and_update_commands_need(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = _write(tools, domain="metrics", command="submit", arguments=["--file=/tmp/req.json"])

    assert "[ERROR]" not in out
    assert "--file=/tmp/req.json" in mock_run.call_args_list[-1].args[0]


@pytest.mark.parametrize(
    "domain",
    [
        "api",
        "acp",
        "alias",
        "auth",
        "agent",
        "completions",
        "extension",
        "runbooks",
        "skills",
        "api-keys",
        "app-keys",
        "authn-mappings",
        "organizations",
        "users",
        "data-deletion",
        "setup",
        "snapshots",
        "format",
    ],
)
@patch("abt.packages.cli_runner.run_capped")
def test_write_rejects_every_denied_domain(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, domain: str) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _write(tools, domain=domain, command="delete")

    assert "[ERROR]" in out
    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


@patch("abt.packages.cli_runner.run_capped")
def test_write_regression_api_method_delete_is_denied(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _write(tools, domain="api", arguments=["--method", "DELETE", "/api/v1/monitor/123"])

    assert "[ERROR]" in out
    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


@patch("abt.packages.cli_runner.run_capped")
def test_write_missing_credentials(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, {"api_key": "", "app_key": ""})
    mock_run.side_effect = dispatch(run(0))

    out = _write(tools, domain="metrics", command="submit", arguments=["--value=1"])

    assert "[ERROR]" in out
    assert "datadog" in out


@pytest.mark.parametrize(
    ("result", "expect_error"),
    [
        (run(0, stdout=""), False),
        (run(2, stdout="", stderr=""), True),
        (run(1, stdout="", stderr="ResponseError(ResponseContent { status: 404 })"), True),
        (run(1, stdout="", stderr="error: unexpected argument"), True),
    ],
    ids=["silent-success", "silent-failure", "api-404", "usage-error"],
)
@patch("abt.packages.cli_runner.run_capped")
def test_write_failure_is_marked_and_silent_success_is_stated(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, result: MagicMock, expect_error: bool
) -> None:
    """A failed write must never come back empty or unmarked (it would read as done), and a
    successful write that prints nothing must say so rather than return ``""``."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(result)

    out = _write(tools, domain="metrics", command="submit", arguments=["--value=1.0"])

    assert out.strip()
    assert out.startswith("[ERROR]") == expect_error
    if not expect_error:
        assert "succeeded" in out


@patch("abt.packages.cli_runner.run_capped")
def test_write_keeps_the_known_http_error_translation(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    blob = "ResponseError(ResponseContent { status: 403, content: ... })"
    mock_run.side_effect = dispatch(run(1, stderr=blob))

    out = _write(tools, domain="metrics", command="submit", arguments=["--value=1.0"])

    assert out.startswith("[ERROR] Datadog rejected")
    assert "HTTP 403" in out
