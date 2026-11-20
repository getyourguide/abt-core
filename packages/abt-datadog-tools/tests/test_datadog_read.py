"""Tests for datadog_read — full validation + execution workflow."""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest
from conftest import (
    FAKE_METRICS_SPEC,
    FAKE_WORKFLOWS_SPEC,
    GOOD_CREDS,
    dispatch,
    find_submodule,
    load_datadog_tools,
    run,
    use_profile,
)


@pytest.fixture(autouse=True)
def _load():
    load_datadog_tools()
    find_submodule("_spec.py").domain_spec.cache_clear()
    find_submodule("_spec.py").domain_names.cache_clear()


def _read(tools, **kwargs) -> str:
    return tools.datadog_read.invoke(kwargs)


@patch("abt.packages.cli_runner.run_capped")
def test_read_runs_read_only_command(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout='{"metrics": ["a", "b"]}'))

    out = _read(tools, domain="metrics", command="list", arguments=["--from=1h"])

    assert "a" in out
    exec_call = mock_run.call_args_list[-1]
    argv = exec_call.args[0]
    assert argv == ["pup", "--output", "json", "metrics", "list", "--from=1h", "--read-only"]
    env = exec_call.kwargs["env"]
    assert env["DD_API_KEY"] == "test-api-key"
    assert env["DD_APP_KEY"] == "test-app-key"
    assert env["DD_SITE"] == "datadoghq.com"


@patch("abt.packages.cli_runner.run_capped")
def test_read_pins_file_token_storage_so_a_cached_login_cannot_override_the_keys(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached OAuth session in the keychain must not take precedence over the configured API keys."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    _read(tools, domain="metrics", command="list")

    env = mock_run.call_args_list[-1].kwargs["env"]
    assert env.get("DD_TOKEN_STORAGE") == "file"


@patch("abt.packages.cli_runner.run_capped")
def test_read_neutralises_ambient_pup_settings_that_change_identity_or_shape(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host pup variables are blanked for every call.

    PUP_FILTER is an ambient --jq that can read env.DD_APP_KEY, PUP_NO_ENVELOPE strips the metadata the
    tools rely on, and DD_ACCESS_TOKEN / DD_ORG select another identity.
    """
    ambient = {
        "PUP_FILTER": "env.DD_APP_KEY",
        "PUP_NO_ENVELOPE": "1",
        "DD_ACCESS_TOKEN": "ambient-token",
        "DD_ORG": "other-org",
        "PUP_OUTPUT": "table",
        "DD_OUTPUT": "table",
    }
    for name, value in ambient.items():
        monkeypatch.setenv(name, value)
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    _read(tools, domain="metrics", command="list")

    env = mock_run.call_args_list[-1].kwargs["env"]
    assert {name: env[name] for name in ambient} == dict.fromkeys(ambient, "")


def test_pup_finds_no_host_config_or_session_even_through_the_xdg_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_argv lets the host's XDG_* through; pup reads its session from XDG_CONFIG_HOME before $HOME/.config."""
    import sys

    from abt.packages.cli_runner import run_argv

    names = ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
    for name in names:
        monkeypatch.setenv(name, f"/host/{name}")
    # XDG_RUNTIME_DIR is passed through on purpose and is not one of the four pup keeps its files under.
    code = f"import os; print(os.environ['HOME']); print(*(os.environ[k] for k in {names!r}), sep='\\n')"

    lines = run_argv([sys.executable, "-c", code], timeout=30, env=find_submodule("_env.py").pup_env()).splitlines()

    home, xdg = lines[0], lines[1:]
    assert len(xdg) == 4
    assert all(path.startswith(home) for path in xdg)


def test_pup_mock_server_is_not_blanked() -> None:
    """pup treats an empty PUP_MOCK_SERVER as set, so unlike the other variables it cannot be blanked."""
    assert "PUP_MOCK_SERVER" not in find_submodule("_env.py").pup_env()


@patch("abt.packages.cli_runner.run_capped")
def test_read_runs_pup_with_an_empty_private_home(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """pup keeps sessions, config and aliases under ~/.config/pup; a private HOME hides all of them."""
    monkeypatch.setenv("HOME", "/somebody/elses/home")
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    _read(tools, domain="metrics", command="list")
    first = mock_run.call_args_list[-1].kwargs["env"]["HOME"]
    _read(tools, domain="metrics", command="list")

    assert first != "/somebody/elses/home"
    assert mock_run.call_args_list[-1].kwargs["env"]["HOME"] == first
    assert os.path.isdir(first)
    assert os.listdir(first) == []


@patch("abt.packages.cli_runner.run_capped")
def test_read_short_flag_is_rejected_with_the_long_form_hint(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = _read(tools, domain="metrics", command="list", arguments=["-n", "5"])

    assert "unknown flag '-n'" in out
    assert "--flag=-value" in out
    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


@patch("abt.packages.cli_runner.run_capped")
def test_read_keeps_pup_envelope_and_minifies_it(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """pup 2.x answers with {status, data, metadata}; --no-agent would have stripped the metadata."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    envelope = {"status": "success", "data": [{"id": "1"}], "metadata": {"count": 1, "truncated": False}}
    mock_run.side_effect = dispatch(run(0, stdout=json.dumps(envelope, indent=2)))

    out = _read(tools, domain="metrics", command="list")

    metadata_first = {"status": "success", "metadata": envelope["metadata"], "data": envelope["data"]}
    assert out == json.dumps(metadata_first, separators=(",", ":"))
    assert "[MORE RESULTS]" not in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_says_when_more_results_exist(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    envelope = {
        "status": "success",
        "data": [],
        "metadata": {"truncated": True, "next_cursor": "abc", "next_action": "pass --cursor abc"},
    }
    mock_run.side_effect = dispatch(run(0, stdout=json.dumps(envelope)))

    out = _read(tools, domain="metrics", command="list")

    assert "[MORE RESULTS]" in out
    assert '"next_cursor":"abc"' in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_rejects_write_command(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="metrics", command="submit")

    assert "[ERROR]" in out
    assert "datadog_write" in out


@pytest.mark.parametrize(
    "domain",
    ["api", "acp", "alias", "auth", "agent", "completions", "extension", "runbooks", "skills", "setup", "snapshots"],
)
@patch("abt.packages.cli_runner.run_capped")
def test_read_rejects_denied_domain_without_spec_lookup(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain=domain, command="", arguments=["--method", "DELETE", "/x"])

    assert "[ERROR]" in out
    assert not [c for c in mock_run.call_args_list if c.args[0][:4] != ["pup", "agent", "schema", "--compact"]], (
        "denylist must short-circuit before any domain spec fetch or execution"
    )


@patch("abt.packages.cli_runner.run_capped")
def test_read_regression_api_method_delete_is_denied(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """`pup api` is labelled read_only upstream but passes raw HTTP methods through, so it stays denied."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="api", arguments=["--method", "DELETE", "/api/v1/monitor/123"])

    assert "[ERROR]" in out
    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


@patch("abt.packages.cli_runner.run_capped")
def test_read_unknown_domain_lists_available_domains(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="bogus", command="list")

    assert "[ERROR]" in out
    listed = out.split("Available domains:")[1]
    assert "metrics" in listed
    assert "api" not in listed.replace("apm", ""), "denied domains must not be offered"


@patch("abt.packages.cli_runner.run_capped")
def test_read_empty_domain_lists_available_domains(mock_run: MagicMock) -> None:
    tools = load_datadog_tools()
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="")

    assert "Available domains" in out
    assert "metrics" in out


@pytest.mark.parametrize("domain", ["logs search", "--compact", "metrics;ls"])
@patch("abt.packages.cli_runner.run_capped")
def test_read_rejects_malformed_domain_before_any_schema_call(mock_run: MagicMock, domain: str) -> None:
    """A domain is handed to `pup agent schema` as one argv element; it must not be able to carry options."""
    tools = load_datadog_tools()
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain=domain, command="x")

    assert "[ERROR]" in out
    assert all(c.args[0] == ["pup", "agent", "schema", "--compact"] for c in mock_run.call_args_list)


@pytest.mark.parametrize("command", ["nonexistent", ""])
@patch("abt.packages.cli_runner.run_capped")
def test_read_wrong_or_empty_command_lists_only_readable_commands(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="metrics", command=command)

    assert "[ERROR]" in out
    assert "metrics list — List metrics" in out
    assert "metrics submit" not in out, "write commands belong to datadog_write"


@pytest.mark.parametrize(
    "flags",
    [
        ["--output=table"],
        ["--output", "json"],
        ["--agent"],
        ["--no-agent"],
        ["--no-envelope"],
        ["--jq=.data"],
        ["--org=acme"],
        ["--yes"],
        ["-o", "table"],
        ["-otable"],
        ["-y"],
    ],
)
@patch("abt.packages.cli_runner.run_capped")
def test_read_rejects_reserved_flags(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="metrics", command="list", arguments=flags)

    assert "[ERROR]" in out
    assert "reserved" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_rejects_any_flag_on_a_command_that_declares_none(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands that declare no flags (monitors get, dashboards get) still reject undeclared flags."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = _read(tools, domain="metrics", command="get", arguments=["system.cpu", "--verbose"])

    assert "[ERROR]" in out
    assert "unknown flag '--verbose'" in out
    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


@pytest.mark.parametrize("flag", ["--file=/etc/passwd", "--output-file=/tmp/x", "--file"])
@patch("abt.packages.cli_runner.run_capped")
def test_read_rejects_local_file_flags(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    """Some read_only commands load a request body from disk or save a download to disk."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = _read(tools, domain="metrics", command="timeseries", arguments=[flag])

    assert "[ERROR]" in out
    assert "local files" in out
    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


@patch("abt.packages.cli_runner.run_capped")
def test_read_does_not_false_positive_on_org_id(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    out = _read(tools, domain="metrics", command="list", arguments=["--org-id=5"])

    assert "reserved" not in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_unknown_flag_suggests_and_shows_usage(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="metrics", command="list", arguments=["--froma=1h"])

    assert "[ERROR]" in out
    assert "Did you mean '--from'" in out
    assert "--limit (int, default 50)" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_missing_credentials(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, {"api_key": "", "app_key": ""})
    mock_run.side_effect = dispatch(run(0))

    out = _read(tools, domain="metrics", command="list")

    assert "[ERROR]" in out
    assert "datadog" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_profile_credentials_override_ambient_env(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DD_API_KEY", "ambient-key")
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    _read(tools, domain="metrics", command="list")

    exec_call = mock_run.call_args_list[-1]
    assert exec_call.kwargs["env"]["DD_API_KEY"] == "test-api-key"


@pytest.mark.parametrize(
    ("status", "expected_fragment"),
    [
        (403, "HTTP 403"),
        (401, "HTTP 401"),
        (429, "rate-limited"),
    ],
)
@patch("abt.packages.cli_runner.run_capped")
def test_read_translates_http_errors(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch, status: int, expected_fragment: str
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    raw = f'Error: failed to list: ResponseError(ResponseContent {{ status: {status}, content: "..." }})'
    mock_run.side_effect = dispatch(run(1, stderr=raw))

    out = _read(tools, domain="metrics", command="list")

    assert "[ERROR]" in out
    assert expected_fragment in out
    assert "ResponseError" not in out
    assert ("will not help" in out) == (status in (401, 403)), "auth errors must say retrying is pointless"


@patch("abt.packages.cli_runner.run_capped")
def test_read_does_not_mangle_successful_output_containing_status_text(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log line legitimately containing 'status: 403' as data must not be misread as pup's own error."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    payload = json.dumps({"logs": [{"message": "GET /x status: 403 client error"}]})
    mock_run.side_effect = dispatch(run(0, stdout=payload))

    out = _read(tools, domain="metrics", command="list")

    assert out == payload
    assert "[ERROR]" not in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_flags_truncated_output_instead_of_returning_bare_broken_json(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    truncated = '{"series": [{"metric": "system.cp' + "\n[OUTPUT TRUNCATED at 500 KB -- see /tmp/x]"
    mock_run.side_effect = dispatch(run(0, stdout=truncated))

    out = _read(tools, domain="metrics", command="list")

    assert "[NOTE]" in out
    assert "narrow the request" in out
    assert "[OUTPUT TRUNCATED" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_caps_output_the_shared_limit_already_truncated(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A response the shared runner already truncated (500 KB) is still cut to the package cap."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    huge = '{"dashboards": [' + '{"id": "abc"},' * 40_000 + "\n[OUTPUT TRUNCATED at 500 KB -- see /tmp/x]"
    mock_run.side_effect = dispatch(run(0, stdout=huge))

    out = _read(tools, domain="metrics", command="list")

    assert len(out) < 76_000
    assert out.startswith("[NOTE]")


@patch("abt.packages.cli_runner.run_capped")
def test_read_empty_output_is_reported_as_success(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout=""))

    out = _read(tools, domain="metrics", command="list")

    assert "succeeded and returned no output" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_cuts_oversized_responses_and_says_how_to_narrow(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large response is cut to the package cap (about 25k tokens), not the shared 500 KB one."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    envelope = {"status": "success", "data": ["x" * 1000] * 300, "metadata": {"truncated": False}}
    mock_run.side_effect = dispatch(run(0, stdout=json.dumps(envelope)))

    out = _read(tools, domain="metrics", command="list")

    assert len(out) < 76_000
    assert "[NOTE] Response cut at 75000" in out
    assert "Narrow the request" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_keeps_the_paging_cursor_when_it_cuts_a_long_page(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The metadata (with the cursor) comes first, so cutting a long response never drops it."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    envelope = {
        "data": ["x" * 1000] * 300,
        "metadata": {"truncated": True, "next_cursor": "CURSOR-1"},
        "status": "success",
    }
    mock_run.side_effect = dispatch(run(0, stdout=json.dumps(envelope)))

    out = _read(tools, domain="metrics", command="list")

    assert '"next_cursor":"CURSOR-1"' in out
    assert "[NOTE] Response cut" in out


@patch("abt.packages.cli_runner.run_capped")
def test_read_never_passes_an_agent_supplied_jq_which_could_read_the_environment(
    mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--jq is refused on every command: pup evaluates it in-process and can read `env.DD_APP_KEY`."""
    tools = load_datadog_tools()
    use_profile(monkeypatch, GOOD_CREDS)
    mock_run.side_effect = dispatch(run(0, stdout="{}"))

    for command, arguments in (("get", ["system.cpu", "--jq=env.DD_APP_KEY"]), ("list", ["--jq", "env"])):
        out = _read(tools, domain="metrics", command=command, arguments=arguments)
        assert "[ERROR]" in out

    assert all(c.args[0][:2] != ["pup", "--output"] for c in mock_run.call_args_list)


def test_no_help_tool_is_exported() -> None:
    """Discovery lives in the validation errors; a separate help tool would duplicate it."""
    tools = load_datadog_tools()

    assert not hasattr(tools, "help")
    assert not hasattr(tools, "query")


def test_fake_spec_fixtures_are_self_consistent() -> None:
    # Guards against a typo silently breaking every test in this module.
    assert FAKE_METRICS_SPEC["commands"][0]["name"] == "metrics"
    assert FAKE_WORKFLOWS_SPEC["commands"][0]["name"] == "workflows"
