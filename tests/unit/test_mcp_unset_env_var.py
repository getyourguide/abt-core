"""An unset ``env_var()`` in ``mcps/*.json`` only fails what connects: a live compile and tool loading.

A compile that is not live (``doctor``, ``compile``, ``list``, ``docs generate``) never connects, so it warns and carries on.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.artifacts import compile_manifest
from abt.contracts.events import CompileStep, EventBus, event_bus_scope_cm
from abt.exceptions import EnvVarResolutionError
from abt.mcps.json_loader import discover_and_register
from abt.mcps.registry import MCPRegistry, MCPSourceConfig
from abt.secrets import resolve_value

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_TOKEN = "ABT_TEST_UNSET_MCP_TOKEN"


def _project(root: Path, *, source: str | None = None) -> Path:
    (root / "agents").mkdir(parents=True)
    (root / "mcps").mkdir()
    (root / "abt.yaml").write_text("name: repro\n", encoding="utf-8")
    (root / "agents" / "hello.md").write_text("---\ndescription: Says hello.\n---\n\nSay hello.\n", encoding="utf-8")
    config = {
        "url": "https://mcp.example.com/mcp",
        "headers": {"Authorization": f"Bearer {{{{ env_var('{_TOKEN}') }}}}"},
    }
    (root / "mcps" / "example.json").write_text(source or json.dumps(config), encoding="utf-8")
    return root


def _offline_compile_messages(root: Path) -> tuple[object, list[str]]:
    messages: list[str] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(CompileStep, lambda event: messages.append(event.message))
        manifest = compile_manifest(root, live=False, use_partial_parse=False)
    return manifest, messages


def test_offline_compile_warns_about_an_unset_env_var_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    manifest, messages = _offline_compile_messages(_project(tmp_path))

    assert [m for m in messages if "needs" in m] == [
        f"⚠ MCP source 'example' needs {_TOKEN} (not set); runs that use it and --live compile will fail."
    ]
    assert [(m.name, m.url) for m in manifest.mcps] == [("example", "https://mcp.example.com/mcp")]


def test_offline_compile_with_the_env_var_set_is_silent_and_keeps_the_secret_out_of_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_TOKEN, "s3cr3t-value")
    manifest, messages = _offline_compile_messages(_project(tmp_path))

    assert not [m for m in messages if "needs" in m]
    assert "s3cr3t-value" not in manifest.model_dump_json()


@pytest.mark.parametrize("live", [False, True])
def test_the_manifest_url_is_the_one_written_in_the_file_never_the_resolved_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """A credential in a URL must not land in ``manifest.json``, which docs and ``abt publish`` read."""
    monkeypatch.setenv(_TOKEN, "s3cr3t-value")
    source = json.dumps({"url": f"https://mcp.example.com/mcp?key={{{{ env_var('{_TOKEN}') }}}}"})
    root = _project(tmp_path, source=source)
    # A live compile would connect to discover tools; the url is what is under test, so compile it mocked.
    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    manifest = compile_manifest(root, live=live, use_partial_parse=False)

    assert [m.url for m in manifest.mcps] == [f"https://mcp.example.com/mcp?key={{{{ env_var('{_TOKEN}') }}}}"]
    assert "s3cr3t-value" not in manifest.model_dump_json()


def test_the_warning_lists_every_unset_variable_once_and_ignores_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("ABT_TEST_B", "ABT_TEST_A"):
        monkeypatch.delenv(name, raising=False)
    source = json.dumps(
        {
            "url": "https://mcp.example.com/mcp?k={{ env_var('ABT_TEST_B') }}",
            "headers": {
                "A": "{{ env_var('ABT_TEST_A') }}",
                "B": "{{ env_var('ABT_TEST_B') }}",
                "C": "{{ env_var('ABT_TEST_WITH_DEFAULT', 'fallback') }}",
            },
        }
    )
    _, messages = _offline_compile_messages(_project(tmp_path, source=source))

    assert [m for m in messages if "needs" in m] == [
        "⚠ MCP source 'example' needs ABT_TEST_A, ABT_TEST_B (not set); runs that use it and --live compile will fail."
    ]


def test_offline_compile_does_not_warn_about_a_source_no_selected_agent_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    root = _project(tmp_path)
    messages: list[str] = []
    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(CompileStep, lambda event: messages.append(event.message))
        compile_manifest(root, live=False, compile_selector="hello", use_partial_parse=False)

    assert not [m for m in messages if "needs" in m]


def test_live_compile_still_fails_on_an_unset_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    with pytest.raises(ValueError, match=rf"MCP source validation failed:\n- example: .*{_TOKEN}"):
        compile_manifest(_project(tmp_path), live=True, use_partial_parse=False)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("not json", id="invalid-json"),
        pytest.param(
            '{"type": "ftp", "url": "https://x", "headers": {"A": "{{ env_var(\'ABT_TEST_UNSET_MCP_TOKEN\') }}"}}',
            id="bad-transport-with-unset-var",
        ),
        pytest.param('{"url": "https://x", "headers": {"A": "{{ env_var( }}"}}', id="malformed-template"),
    ],
)
def test_offline_compile_still_fails_on_problems_that_do_not_depend_on_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    with pytest.raises(ValueError, match="MCP source validation failed"):
        compile_manifest(_project(tmp_path, source=source), live=False, use_partial_parse=False)


def test_doctor_passes_with_an_unset_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.cli import _cli

    monkeypatch.delenv(_TOKEN, raising=False)
    root = _project(tmp_path)
    result = CliRunner().invoke(_cli, ["doctor", "--project-root", str(root), "--no-partial-parse"])

    assert result.exit_code == 0, result.output


def test_loading_tools_fails_on_an_unset_env_var_naming_source_and_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run-time half of the contract: an offline compile lets the variable through, so the load must not skip it."""
    monkeypatch.delenv(_TOKEN, raising=False)
    registry = MCPRegistry()
    discover_and_register(_project(tmp_path).joinpath("mcps"), registry)

    with pytest.raises(EnvVarResolutionError, match=f"MCP source 'example'.*{_TOKEN}") as raised:
        asyncio.run(registry.aload_tools(["example__*"]))
    assert raised.value.code == "E_ENV_VAR_MISSING"


def test_loading_tools_names_every_unset_variable_of_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("ABT_TEST_B", "ABT_TEST_A"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "multi.json").write_text(
        json.dumps({"url": "https://x/{{ env_var('ABT_TEST_B') }}", "headers": {"A": "{{ env_var('ABT_TEST_A') }}"}})
    )
    registry = MCPRegistry()
    discover_and_register(tmp_path, registry)

    with pytest.raises(EnvVarResolutionError, match="ABT_TEST_A, ABT_TEST_B"):
        asyncio.run(registry.aload_tools(["multi__*"]))


def test_loading_tools_reports_every_unset_source_in_one_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    for name in ("one", "two"):
        (tmp_path / f"{name}.json").write_text(
            json.dumps({"url": "https://x/mcp", "headers": {"A": f"{{{{ env_var('{_TOKEN}') }}}}"}})
        )
    registry = MCPRegistry()
    discover_and_register(tmp_path, registry)

    with pytest.raises(EnvVarResolutionError) as raised:
        asyncio.run(registry.aload_tools(["one__*", "two__*"]))
    assert "MCP source 'one'" in raised.value.message
    assert "MCP source 'two'" in raised.value.message
    assert raised.value.code == "E_ENV_VAR_MISSING"


def test_an_unset_env_var_is_not_logged_as_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The caller reports it; an expected misconfiguration needs no stack trace."""
    monkeypatch.delenv(_TOKEN, raising=False)
    registry = MCPRegistry()
    discover_and_register(_project(tmp_path).joinpath("mcps"), registry)

    with pytest.raises(ValueError, match="MCP source validation failed"):
        registry.validate_sources_strict()
    assert not [r for r in caplog.records if r.exc_info]


def test_loading_tools_still_skips_a_source_with_a_broken_file(tmp_path: Path) -> None:
    (tmp_path / "broken.json").write_text("not json")
    registry = MCPRegistry()
    discover_and_register(tmp_path, registry)

    assert asyncio.run(registry.aload_tools(["broken__*"])) == []


def test_validate_sources_lax_reports_unset_names_and_never_caches_a_placeholder_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    registry = MCPRegistry()
    discover_and_register(_project(tmp_path).joinpath("mcps"), registry)

    assert registry.validate_sources_lax() == {"example": [_TOKEN]}
    assert isinstance(registry._sources["example"], Path)

    monkeypatch.setenv(_TOKEN, "now-set")
    assert registry.validate_sources_lax() == {}
    assert registry._resolve("example").client_config["headers"] == {"Authorization": "Bearer now-set"}


def test_docs_listing_keeps_a_source_whose_env_var_is_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    registry = MCPRegistry()
    discover_and_register(_project(tmp_path).joinpath("mcps"), registry)

    assert registry.list_mcp_sources_for_docs() == [
        {"name": "example", "url": "https://mcp.example.com/mcp", "transport": "http"}
    ]


def test_docs_listing_shows_a_registered_source_url_only_when_it_sets_url_template() -> None:
    """A plugin-built source holds an already-resolved ``client_config["url"]``, which may carry a credential."""
    registry = MCPRegistry()
    config = {"url": "https://mcp.example.com/mcp?key=s3cr3t-value"}
    registry.register(MCPSourceConfig(name="plain", transport="http", client_config=config))
    registry.register(
        MCPSourceConfig(
            name="shown", transport="http", client_config=config, url_template="https://mcp.example.com/mcp"
        )
    )

    assert registry.list_mcp_sources_for_docs() == [
        {"name": "plain", "url": "", "transport": "http"},
        {"name": "shown", "url": "https://mcp.example.com/mcp", "transport": "http"},
    ]


def test_resolve_value_collects_unset_names_instead_of_raising_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_TOKEN, raising=False)
    missing: list[str] = []

    assert resolve_value(f"a-{{{{ env_var('{_TOKEN}') }}}}-b", missing=missing) == "a--b"
    assert missing == [_TOKEN]
    with pytest.raises(EnvVarResolutionError):
        resolve_value(f"{{{{ env_var('{_TOKEN}') }}}}")
