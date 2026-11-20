"""Tests for spec fetching, caching, and command-tree resolution."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from conftest import FAKE_METRICS_SPEC, FAKE_WORKFLOWS_SPEC, find_submodule, load_datadog_tools


@pytest.fixture(autouse=True)
def _load():
    load_datadog_tools()
    find_submodule("_spec.py").domain_spec.cache_clear()
    find_submodule("_spec.py").domain_names.cache_clear()


def _spec():
    return find_submodule("_spec.py")


# -- pure command-tree tests: no subprocess involved -------------------------------------


def test_find_command_resolves_nested_path() -> None:
    entry = _spec().find_command(FAKE_WORKFLOWS_SPEC, "instances list")
    assert entry is not None
    assert entry["full_path"] == "workflows instances list"


def test_find_command_rejects_intermediate_node() -> None:
    """'workflows instances' still has children — not itself executable."""
    assert _spec().find_command(FAKE_WORKFLOWS_SPEC, "instances") is None


def test_find_command_empty_command_returns_none() -> None:
    assert _spec().find_command(FAKE_METRICS_SPEC, "") is None
    assert _spec().find_command(FAKE_METRICS_SPEC, "   ") is None


def test_find_command_unknown_path_returns_none() -> None:
    assert _spec().find_command(FAKE_METRICS_SPEC, "nonexistent") is None


def test_find_command_resolves_single_word() -> None:
    entry = _spec().find_command(FAKE_METRICS_SPEC, "list")
    assert entry is not None
    assert entry["full_path"] == "metrics list"


@pytest.mark.parametrize("value", [True])
def test_is_read_only_true(value) -> None:
    assert _spec().is_read_only({"read_only": value}) is True


@pytest.mark.parametrize("value", [False, None, "true", 1])
def test_is_read_only_fails_closed(value) -> None:
    assert _spec().is_read_only({"read_only": value}) is False


def test_prune_projects_expected_fields() -> None:
    entry = _spec().find_command(FAKE_METRICS_SPEC, "list")
    pruned = _spec().prune(entry)
    assert set(pruned.keys()) == {"name", "full_path", "description", "read_only", "args", "flags"}
    assert pruned["full_path"] == "metrics list"


def test_list_commands_flattens_domain_tree() -> None:
    paths = {c["full_path"] for c in _spec().list_commands(FAKE_METRICS_SPEC)}
    assert paths == {"metrics list", "metrics get", "metrics timeseries", "metrics submit"}


def test_list_commands_flattens_nested_domain_tree() -> None:
    paths = {c["full_path"] for c in _spec().list_commands(FAKE_WORKFLOWS_SPEC)}
    assert paths == {"workflows instances list"}


# -- subprocess-backed tests --------------------------------------------------------------


def _run(returncode: int, stdout: str = "", stderr: str = "") -> MagicMock:
    return MagicMock(truncated=False, returncode=returncode, stdout=stdout, stderr=stderr)


@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_fetches_and_parses(mock_run: MagicMock) -> None:
    mock_run.return_value = _run(0, stdout=json.dumps(FAKE_METRICS_SPEC))
    spec = _spec().domain_spec("metrics")
    assert spec["version"] == "2.4.1"
    argv = mock_run.call_args[0][0]
    assert argv == ["pup", "agent", "schema", "metrics"]


@patch("abt.packages.cli_runner.run_capped")
def test_schema_fetch_runs_in_the_isolated_pup_env(mock_run: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Schema fetches use the isolated environment: with a host login, pup can print a refresh notice before the JSON."""
    monkeypatch.setenv("HOME", "/somebody/elses/home")
    monkeypatch.setenv("PUP_FILTER", "env.DD_APP_KEY")
    mock_run.return_value = _run(0, stdout=json.dumps(FAKE_METRICS_SPEC))

    _spec().domain_spec("metrics")

    env = mock_run.call_args.kwargs["env"]
    assert env["HOME"] != "/somebody/elses/home"
    assert env["PUP_FILTER"] == ""
    assert env.get("DD_TOKEN_STORAGE") == "file"
    assert "DD_API_KEY" not in env


@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_is_cached(mock_run: MagicMock) -> None:
    mock_run.return_value = _run(0, stdout=json.dumps(FAKE_METRICS_SPEC))
    _spec().domain_spec("metrics")
    _spec().domain_spec("metrics")
    assert mock_run.call_count == 1


@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_unknown_domain_raises_unknown_domain_error(mock_run: MagicMock) -> None:
    mock_run.return_value = _run(1, stderr="Error: unknown command 'bogus-domain' under 'pup'; valid subcommands: logs")
    with pytest.raises(_spec().UnknownDomainError, match="unknown domain 'bogus-domain'"):
        _spec().domain_spec("bogus-domain")


@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_rejects_non_json_with_pups_own_message(mock_run: MagicMock) -> None:
    mock_run.return_value = _run(0, stdout="plain text, not a spec")
    with pytest.raises(_spec().SpecError, match="plain text"):
        _spec().domain_spec("metrics")


@pytest.mark.parametrize("version", ["0.63.0", "1.27.1", "3.0.0"])
@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_rejects_unsupported_version(mock_run: MagicMock, version: str) -> None:
    """pup 1.x has no `agent schema`, and 3.x is unvalidated: the spec is a security policy."""
    bad = {**FAKE_METRICS_SPEC, "version": version}
    mock_run.return_value = _run(0, stdout=json.dumps(bad))
    with pytest.raises(_spec().SpecError, match="outside the supported range"):
        _spec().domain_spec("metrics")


@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_rejects_unparseable_version(mock_run: MagicMock) -> None:
    bad = {**FAKE_METRICS_SPEC, "version": "not-a-version"}
    mock_run.return_value = _run(0, stdout=json.dumps(bad))
    with pytest.raises(_spec().SpecError):
        _spec().domain_spec("metrics")


@pytest.mark.parametrize("domain", ["", "--compact", "logs search", "Logs", "help;ls"])
def test_domain_spec_rejects_non_domain_tokens_without_a_subprocess_call(
    monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    """A domain becomes one argv element of `pup agent schema`; it must not be able to carry an option."""
    spec_mod = _spec()
    called = []
    monkeypatch.setattr(spec_mod, "run_argv", lambda *a, **k: called.append(1) or "")
    with pytest.raises(spec_mod.UnknownDomainError):
        spec_mod.domain_spec(domain)
    assert not called


@patch("abt.packages.cli_runner.run_capped")
def test_domain_spec_rejects_truncated_output(mock_run: MagicMock) -> None:
    """A truncated spec is invalid JSON; must fail with a clear message, not a JSONDecodeError."""
    truncated = json.dumps(FAKE_METRICS_SPEC)[:20] + "\n[OUTPUT TRUNCATED at 500 KB -- see /tmp/x]"
    mock_run.return_value = _run(0, stdout=truncated)
    with pytest.raises(_spec().SpecError, match="truncated"):
        _spec().domain_spec("metrics")


def test_domain_spec_missing_binary_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    spec_mod = _spec()
    monkeypatch.setattr(spec_mod, "ensure_binary", lambda name: f"{name}: command not found")
    with pytest.raises(spec_mod.SpecError, match="command not found"):
        spec_mod.domain_spec("metrics")


@patch("abt.packages.cli_runner.run_capped")
def test_domain_names_reads_the_compact_schema_once(mock_run: MagicMock) -> None:
    mock_run.return_value = _run(
        0, stdout=json.dumps({"version": "2.4.1", "commands": [{"name": "logs"}, {"name": "slos"}]})
    )
    assert _spec().domain_names() == ("logs", "slos")
    assert _spec().domain_names() == ("logs", "slos")
    assert mock_run.call_count == 1
    assert mock_run.call_args[0][0] == ["pup", "agent", "schema", "--compact"]
