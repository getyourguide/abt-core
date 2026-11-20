"""Optional-extra detection: provider -> extra map, factory errors and the ``abt init`` next step."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.infra import extras
from abt.infra.extras import install_command, missing_provider_message, missing_provider_package
from abt.llm_providers import create_model
from abt.profiles import ProfileTarget


@pytest.fixture
def nothing_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extras, "_is_installed", lambda package: False)


@pytest.mark.parametrize(
    ("provider", "package", "extra"),
    [
        ("openai", "langchain_openai", "openai"),
        ("azure_openai", "langchain_openai", "openai"),
        ("bedrock_converse", "langchain_aws", "bedrock"),
        ("anthropic", "langchain_anthropic", "anthropic"),
        (" OpenAI ", "langchain_openai", "openai"),
    ],
)
def test_missing_provider_package_maps_provider_to_extra(
    nothing_installed: None, provider: str, package: str, extra: str
) -> None:
    assert missing_provider_package(provider) == (package, extra)


def test_missing_provider_package_ignores_unmapped_and_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extras, "_is_installed", lambda package: False)
    assert missing_provider_package("groq") is None
    assert missing_provider_package(None) is None
    monkeypatch.setattr(extras, "_is_installed", lambda package: True)
    assert missing_provider_package("openai") is None


def test_message_names_the_extra_and_the_install_command() -> None:
    message = missing_provider_message("openai", "langchain_openai", "openai")
    assert "'openai' extra" in message
    assert install_command("openai") in message
    assert "uv sync --extra" not in message


@pytest.mark.parametrize(
    ("model_id", "extra"),
    [("openai:gpt-4.1-mini", "openai"), ("bedrock_converse:m", "bedrock"), ("anthropic:claude-x", "anthropic")],
)
def test_create_model_names_the_missing_extra(nothing_installed: None, model_id: str, extra: str) -> None:
    profile = ProfileTarget(model_id=model_id, credentials={"openai": {"api_key": "x"}, "anthropic": {"api_key": "x"}})
    with pytest.raises(ImportError, match=rf"'{extra}' extra.*abt-core\[{extra}\]"):
        create_model(profile)


@pytest.mark.parametrize(("provider", "extra"), [("openai", "openai"), ("bedrock", "bedrock")])
def test_init_next_steps_name_a_missing_provider_extra(
    nothing_installed: None, tmp_path: Path, provider: str, extra: str
) -> None:
    from abt.cli import _cli

    result = CliRunner().invoke(
        _cli,
        ["init", "demo", "--project-root", str(tmp_path), "--no-input", "--template", "basic", "--provider", provider],
    )
    assert result.exit_code == 0, result.output
    assert f"abt-core[{extra}]" in result.output


def test_init_next_steps_stay_quiet_when_the_extra_is_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from abt.cli import _cli

    monkeypatch.setattr(extras, "_is_installed", lambda package: True)
    result = CliRunner().invoke(
        _cli,
        ["init", "demo", "--project-root", str(tmp_path), "--no-input", "--template", "basic", "--provider", "openai"],
    )
    assert result.exit_code == 0, result.output
    assert "abt-core[" not in result.output


@pytest.mark.parametrize("extra", ["quickjs", "collapse", "braintrust"])
def test_optional_feature_warnings_give_an_install_command_not_a_contributor_command(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, extra: str
) -> None:
    import logging

    from abt.infra import code_interpreter, collapse
    from abt.infra.observability import braintrust_callbacks

    monkeypatch.setattr(code_interpreter, "_CODE_INTERPRETER_AVAILABLE", False)
    monkeypatch.setattr(collapse, "_COLLAPSE_AVAILABLE", False)
    monkeypatch.setitem(sys.modules, "braintrust", None)
    braintrust_callbacks.reset_braintrust_for_tests()
    try:
        with caplog.at_level(logging.WARNING, logger="abt"):
            if extra == "quickjs":
                code_interpreter.build_code_interpreter_middleware(code_interpreter.CodeInterpreterSettings())
            elif extra == "collapse":
                collapse.build_collapse_middleware(collapse.CollapseSettings())
            else:
                braintrust_callbacks._ensure_braintrust_ready()
    finally:
        braintrust_callbacks.reset_braintrust_for_tests()
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert install_command(extra) in messages
    assert "uv sync" not in messages


def test_a_blocked_import_counts_as_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "langchain_anthropic", None)
    assert missing_provider_package("anthropic") == ("langchain_anthropic", "anthropic")
