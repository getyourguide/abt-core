"""Unit tests for abt.models — pluggable model provider registry."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from abt.profiles import ProfileTarget


@pytest.fixture(autouse=True)
def _reset_model_provider_entrypoint_cache() -> None:
    """``create_model`` caches ``abt.model_providers`` entry points; clear so patched EP tests stay isolated."""
    from abt.llm_providers import reset_model_provider_entrypoint_cache

    reset_model_provider_entrypoint_cache()
    yield
    reset_model_provider_entrypoint_cache()


def _profile(**kwargs) -> ProfileTarget:
    base = {
        "model_id": "bedrock_converse:anthropic.claude-v2",
        "region": "us-east-1",
        "max_tokens": 4096,
    }
    base.update(kwargs)
    base.pop("type", None)  # ``type`` is not a profile field
    return ProfileTarget.model_validate(base)


def _mock_profile(model_id: str = "bedrock_converse:m") -> MagicMock:
    """Build a plain mock that bypasses pydantic validation — useful for testing empty model IDs.

    Provider is selected by the ``provider:`` prefix on *model_id* (there is no ``type`` field).
    """
    p = MagicMock(
        spec=[
            "model_id",
            "region",
            "max_tokens",
            "temperature",
            "model_kwargs",
            "timeout",
            "max_retries",
            "get_credentials",
            "to_model_kwargs",
            "providers",
        ]
    )
    p.model_id = model_id
    p.region = "us-east-1"
    p.max_tokens = 4096
    p.temperature = None
    p.model_kwargs = None
    p.timeout = None
    p.max_retries = None
    p.providers = {}
    p.get_credentials = lambda ns: {}
    # Delegate to the real choke point so kwargs assembly stays faithful to production.
    p.to_model_kwargs = lambda extra=None: ProfileTarget.to_model_kwargs(p, extra)
    return p


# ---------------------------------------------------------------------------
# register_provider + MODEL_PROVIDERS
# ---------------------------------------------------------------------------


def test_register_provider_adds_to_registry() -> None:
    from abt.llm_providers import MODEL_PROVIDERS, register_provider

    @register_provider("_test_dummy_provider")
    def _dummy(profile, *, model_id, extra_model_kwargs=None):
        return f"dummy:{model_id}"

    assert "_test_dummy_provider" in MODEL_PROVIDERS
    assert MODEL_PROVIDERS["_test_dummy_provider"] is _dummy
    del MODEL_PROVIDERS["_test_dummy_provider"]


def test_all_builtin_providers_registered() -> None:
    from abt.llm_providers import MODEL_PROVIDERS

    for name in ("bedrock_converse", "openai", "anthropic", "azure_openai"):
        assert name in MODEL_PROVIDERS


# ---------------------------------------------------------------------------
# create_model error paths
# ---------------------------------------------------------------------------


def test_create_model_unknown_provider_delegates_to_langchain_which_raises() -> None:
    """A prefix with no abt-native factory is delegated to init_chat_model, which
    raises its own provider-listing error."""
    from abt.llm_providers import create_model

    profile = _mock_profile(model_id="unknown_provider_xyz:m")
    with pytest.raises(ValueError, match="Unable to infer model provider"):
        create_model(profile)


def test_create_model_raises_for_missing_supervisor_model_id() -> None:
    from abt.llm_providers import create_model

    # Use mock to bypass pydantic min_length; whitespace model_id becomes "" after strip
    profile = _mock_profile(model_id="   ")
    with pytest.raises(ValueError, match="Missing model id for supervisor"):
        create_model(profile, model_id="   ")


def test_create_model_raises_for_missing_model_id_for_subagent() -> None:
    from abt.llm_providers import create_model

    profile = _mock_profile(model_id="bedrock_converse:m")
    with pytest.raises(ValueError, match="Missing model id for subagent"):
        create_model(profile, model_id="   ", subagent=True)


# ---------------------------------------------------------------------------
# create_model dispatches to correct factory (mocked)
# ---------------------------------------------------------------------------


def test_create_model_dispatches_to_bedrock_factory() -> None:
    from abt.llm_providers import MODEL_PROVIDERS, create_model

    mock_factory = MagicMock(return_value="bedrock_model")
    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = mock_factory
        profile = _profile(model_id="bedrock_converse:claude-3")
        result = create_model(profile, model_id="bedrock_converse:claude-3", extra_model_kwargs={"temperature": 0.5})
        # The provider prefix is stripped before reaching the factory.
        mock_factory.assert_called_once_with(profile, model_id="claude-3", extra_model_kwargs={"temperature": 0.5})
        assert result == "bedrock_model"
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_create_model_logs_only_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    from abt.llm_providers import MODEL_PROVIDERS, create_model

    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = MagicMock(return_value="m")
        with caplog.at_level(logging.DEBUG, logger="abt.llm_providers"):
            create_model(_profile(model_id="bedrock_converse:claude-3"))
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original

    records = [r for r in caplog.records if r.name == "abt.llm_providers"]
    assert [r.levelno for r in records] == [logging.DEBUG]
    msg = records[0].getMessage()
    assert "claude-3" in msg


def test_create_model_uses_model_id_when_subagent_true() -> None:
    from abt.llm_providers import MODEL_PROVIDERS, create_model

    mock_factory = MagicMock(return_value="subagent_model")
    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = mock_factory
        profile = _profile(model_id="bedrock_converse:supervisor-id")
        create_model(profile, subagent=True)
        called_model_id = mock_factory.call_args.kwargs["model_id"]
        assert called_model_id == "supervisor-id"
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_create_model_explicit_model_id_overrides_profile() -> None:
    from abt.llm_providers import MODEL_PROVIDERS, create_model

    mock_factory = MagicMock(return_value="override_model")
    original = MODEL_PROVIDERS.get("bedrock_converse")
    try:
        MODEL_PROVIDERS["bedrock_converse"] = mock_factory
        profile = _profile(model_id="bedrock_converse:profile-id")
        create_model(profile, model_id="bedrock_converse:explicit-override")
        called_model_id = mock_factory.call_args.kwargs["model_id"]
        assert called_model_id == "explicit-override"
    finally:
        if original is not None:
            MODEL_PROVIDERS["bedrock_converse"] = original


def test_openai_factory_raises_when_api_key_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda _package: True)  # credential checks, not extras
    from abt.llm_providers import MODEL_PROVIDERS

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    profile = _mock_profile(model_id="gpt-4o-mini")
    profile.get_credentials = lambda _ns: {}
    with pytest.raises(ValueError, match="Missing API key for OpenAI"):
        MODEL_PROVIDERS["openai"](profile, model_id="gpt-4o-mini")


def test_anthropic_factory_raises_when_api_key_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.llm_providers import MODEL_PROVIDERS

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    profile = _mock_profile(model_id="claude-3")
    profile.get_credentials = lambda _ns: {}
    with pytest.raises(ValueError, match="Missing API key for Anthropic"):
        MODEL_PROVIDERS["anthropic"](profile, model_id="claude-3")


def test_azure_factory_raises_when_endpoint_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda _package: True)  # credential checks, not extras
    from abt.llm_providers import MODEL_PROVIDERS

    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    profile = _mock_profile(model_id="dep")
    profile.get_credentials = lambda _ns: {"api_key": "k"}
    with pytest.raises(ValueError, match="Missing Azure OpenAI endpoint"):
        MODEL_PROVIDERS["azure_openai"](profile, model_id="dep")


def test_azure_factory_raises_when_api_key_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda _package: True)  # credential checks, not extras
    from abt.llm_providers import MODEL_PROVIDERS

    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    profile = _mock_profile(model_id="dep")
    profile.get_credentials = lambda _ns: {"azure_endpoint": "https://example.openai.azure.com"}
    with pytest.raises(ValueError, match="Missing API key for Azure OpenAI"):
        MODEL_PROVIDERS["azure_openai"](profile, model_id="dep")


# ---------------------------------------------------------------------------
# abt.model_providers entry points
# ---------------------------------------------------------------------------


def test_entrypoint_model_provider_used_by_create_model() -> None:
    from abt.llm_providers import create_model

    def fake_factory(profile, *, model_id, extra_model_kwargs=None):
        temp = (extra_model_kwargs or {}).get("temperature", "none")
        return f"ep:{model_id}:{temp}"

    ep = MagicMock()
    ep.name = "custom_entry_llm"
    ep.load.return_value = fake_factory

    with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"abt.model_providers": [ep]}):
        profile = _mock_profile(model_id="custom_entry_llm:mid")
        out = create_model(profile, extra_model_kwargs={"temperature": 0.33})
    assert out == "ep:mid:0.33"


def test_entrypoint_model_provider_name_is_normalized_to_lower() -> None:
    from abt.llm_providers import create_model

    ep = MagicMock()
    ep.name = "My_Custom_Llm"
    ep.load.return_value = lambda _p, *, model_id, extra_model_kwargs=None: f"ok:{model_id}"

    with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"abt.model_providers": [ep]}):
        # Prefix uses the original (non-normalised) name; resolution lower-cases it.
        profile = _mock_profile(model_id="My_Custom_Llm:z")
        assert create_model(profile) == "ok:z"


def test_builtin_model_provider_wins_over_same_name_entrypoint() -> None:
    """``MODEL_PROVIDERS`` (built-ins / @register_provider) is checked before entry points."""
    from abt.llm_providers import MODEL_PROVIDERS, create_model

    ep = MagicMock()
    ep.name = "openai"
    ep.load.return_value = lambda *a, **k: "ENTRYPOINT_SHOULD_NOT_RUN"

    eps_root = MagicMock()
    eps_root.select.return_value = [ep]

    wins = MagicMock(return_value="BUILTIN_WIN")
    original = MODEL_PROVIDERS["openai"]
    try:
        MODEL_PROVIDERS["openai"] = wins
        with patch("abt.contracts.registry.importlib.metadata.entry_points", return_value=eps_root):
            profile = _mock_profile(model_id="openai:x")
            out = create_model(profile)
        assert out == "BUILTIN_WIN"
        wins.assert_called_once()
    finally:
        MODEL_PROVIDERS["openai"] = original


def test_entrypoint_model_provider_load_failure_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    from abt.llm_providers import _discover_entrypoint_model_providers

    ep = MagicMock()
    ep.name = "broken_ep"
    ep.load.side_effect = ImportError("missing optional dep")

    with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"abt.model_providers": [ep]}):
        with caplog.at_level(logging.WARNING, logger="abt.contracts.registry"):
            out = _discover_entrypoint_model_providers()
    assert out == {}
    assert "broken_ep" in caplog.text
    assert "missing optional dep" in caplog.text


# ---------------------------------------------------------------------------
# to_model_kwargs — the single choke point for chat-model constructor kwargs
# ---------------------------------------------------------------------------


def test_to_model_kwargs_agent_max_tokens_override_wins_over_profile_default() -> None:
    """Regression: an agent's model_kwargs.max_tokens must reach the real
    request, not be silently clobbered by the profile's max_tokens default."""
    profile = _profile(max_tokens=10_000)
    kw = profile.to_model_kwargs({"max_tokens": 20_000})
    assert kw["max_tokens"] == 20_000


def test_to_model_kwargs_omits_reliability_when_neither_set() -> None:
    """Unset reliability fields must NOT be forwarded — preserves provider defaults."""
    kw = _profile().to_model_kwargs()
    assert "timeout" not in kw
    assert "max_retries" not in kw


def test_to_model_kwargs_only_timeout_when_only_timeout_set() -> None:
    kw = _profile(timeout=12.5).to_model_kwargs()
    assert kw["timeout"] == 12.5
    assert "max_retries" not in kw


def test_to_model_kwargs_only_max_retries_when_only_max_retries_set() -> None:
    kw = _profile(max_retries=5).to_model_kwargs()
    assert kw["max_retries"] == 5
    assert "timeout" not in kw


def test_to_model_kwargs_both_when_both_set() -> None:
    kw = _profile(timeout=30.0, max_retries=3).to_model_kwargs()
    assert kw["timeout"] == 30.0
    assert kw["max_retries"] == 3


def test_to_model_kwargs_precedence_contract() -> None:
    """model_kwargs < tunable (temperature/max_tokens) < extra < authoritative (reliability)."""
    profile = _profile(
        max_tokens=4096,
        temperature=0.2,
        timeout=30.0,
        model_kwargs={"temperature": 0.9, "top_p": 0.5, "max_tokens": 111},
    )
    # ``extra`` (the agent/project layer) overrides both temperature and max_tokens —
    # both are tunable, so an agent's frontmatter model_kwargs reaches the real request.
    kw = profile.to_model_kwargs({"temperature": 0.7, "max_tokens": 999})
    assert kw["top_p"] == 0.5  # passthrough from model_kwargs
    assert kw["temperature"] == 0.7  # extra beats profile field beats model_kwargs
    assert kw["max_tokens"] == 999  # extra beats profile field beats model_kwargs
    assert kw["timeout"] == 30.0  # authoritative reliability field applied last


def test_bedrock_factory_forwards_reliability_kwargs() -> None:
    """Integration check: the bedrock factory forwards both fields to ChatBedrockConverse."""
    import sys

    fake_module = MagicMock()
    fake_ctor = MagicMock(return_value="chat")
    fake_module.ChatBedrockConverse = fake_ctor
    with patch.dict(sys.modules, {"langchain_aws": fake_module}):
        from abt.llm_providers import MODEL_PROVIDERS

        profile = _profile(timeout=45.0, max_retries=4)
        MODEL_PROVIDERS["bedrock_converse"](profile, model_id="m", extra_model_kwargs={"temperature": 0.1})

    fake_ctor.assert_called_once()
    kwargs = fake_ctor.call_args.kwargs
    assert kwargs["timeout"] == 45.0
    assert kwargs["max_retries"] == 4


def test_bedrock_factory_omits_reliability_kwargs_when_unset() -> None:
    """Regression guard: unset fields must not leak ``timeout=None`` / ``max_retries=None`` to the ctor."""
    import sys

    fake_module = MagicMock()
    fake_ctor = MagicMock(return_value="chat")
    fake_module.ChatBedrockConverse = fake_ctor
    with patch.dict(sys.modules, {"langchain_aws": fake_module}):
        from abt.llm_providers import MODEL_PROVIDERS

        profile = _profile()
        MODEL_PROVIDERS["bedrock_converse"](profile, model_id="m", extra_model_kwargs={"temperature": 0.1})

    kwargs = fake_ctor.call_args.kwargs
    assert "timeout" not in kwargs
    assert "max_retries" not in kwargs


def test_profile_target_rejects_negative_max_retries() -> None:
    """``max_retries`` must be non-negative (pydantic ge=0 constraint)."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProfileTarget.model_validate(
            {"type": "bedrock_converse", "model_id": "m", "max_retries": -1},
        )


def test_profile_target_rejects_non_positive_timeout() -> None:
    """``timeout`` must be > 0 when set (pydantic gt=0 constraint)."""
    from pydantic import ValidationError

    for bad in (0, -0.1, -5):
        with pytest.raises(ValidationError):
            ProfileTarget.model_validate(
                {"type": "bedrock_converse", "model_id": "m", "timeout": bad},
            )


# ---------------------------------------------------------------------------
# Cross-provider forwarding — guard against kwarg drift across factories.
# Each factory imports its langchain client lazily, so we patch ``sys.modules``
# with a fake before invoking it.
# ---------------------------------------------------------------------------


def _assert_factory_forwards_reliability_kwargs(
    *,
    fake_module_name: str,
    ctor_attr: str,
    provider_name: str,
    profile: ProfileTarget,
    monkeypatch: pytest.MonkeyPatch,
    extra_model_kwargs: dict | None = None,
) -> dict:
    """Invoke ``MODEL_PROVIDERS[provider_name]`` with a faked langchain client and return ctor kwargs."""
    import sys

    fake_module = MagicMock()
    fake_ctor = MagicMock(return_value="chat")
    setattr(fake_module, ctor_attr, fake_ctor)
    monkeypatch.setitem(sys.modules, fake_module_name, fake_module)

    from abt.llm_providers import MODEL_PROVIDERS

    if extra_model_kwargs is None:
        extra_model_kwargs = {"temperature": 0.1}
    MODEL_PROVIDERS[provider_name](profile, model_id="m", extra_model_kwargs=extra_model_kwargs)
    fake_ctor.assert_called_once()
    return fake_ctor.call_args.kwargs


def test_openai_factory_forwards_reliability_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    profile = _profile(model_id="gpt-4o", timeout=22.5, max_retries=7)
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_openai",
        ctor_attr="ChatOpenAI",
        provider_name="openai",
        profile=profile,
        monkeypatch=monkeypatch,
    )
    assert kwargs["timeout"] == 22.5
    assert kwargs["max_retries"] == 7


def test_openai_factory_omits_reliability_kwargs_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    profile = _profile(model_id="gpt-4o")
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_openai",
        ctor_attr="ChatOpenAI",
        provider_name="openai",
        profile=profile,
        monkeypatch=monkeypatch,
    )
    assert "timeout" not in kwargs
    assert "max_retries" not in kwargs


def test_anthropic_factory_forwards_reliability_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    profile = _profile(model_id="claude-3", timeout=15.0, max_retries=2)
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_anthropic",
        ctor_attr="ChatAnthropic",
        provider_name="anthropic",
        profile=profile,
        monkeypatch=monkeypatch,
    )
    assert kwargs["timeout"] == 15.0
    assert kwargs["max_retries"] == 2


def test_anthropic_factory_agent_max_tokens_override_reaches_ctor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the outgoing ChatAnthropic ctor call must carry the
    agent's overridden max_tokens (as sent via extra_model_kwargs), not the profile's default."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    profile = _profile(model_id="claude-3", max_tokens=10_000)
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_anthropic",
        ctor_attr="ChatAnthropic",
        provider_name="anthropic",
        profile=profile,
        monkeypatch=monkeypatch,
        extra_model_kwargs={"temperature": 0.1, "max_tokens": 20_000},
    )
    assert kwargs["max_tokens"] == 20_000


def test_anthropic_factory_omits_reliability_kwargs_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    profile = _profile(model_id="claude-3")
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_anthropic",
        ctor_attr="ChatAnthropic",
        provider_name="anthropic",
        profile=profile,
        monkeypatch=monkeypatch,
    )
    assert "timeout" not in kwargs
    assert "max_retries" not in kwargs


def test_azure_factory_forwards_reliability_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    profile = _profile(model_id="dep", timeout=8.0, max_retries=1)
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_openai",
        ctor_attr="AzureChatOpenAI",
        provider_name="azure_openai",
        profile=profile,
        monkeypatch=monkeypatch,
    )
    assert kwargs["timeout"] == 8.0
    assert kwargs["max_retries"] == 1


def test_azure_factory_omits_reliability_kwargs_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://example.openai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    profile = _profile(model_id="dep")
    kwargs = _assert_factory_forwards_reliability_kwargs(
        fake_module_name="langchain_openai",
        ctor_attr="AzureChatOpenAI",
        provider_name="azure_openai",
        profile=profile,
        monkeypatch=monkeypatch,
    )
    assert "timeout" not in kwargs
    assert "max_retries" not in kwargs
