"""Unit tests for profiles.yaml discovery and loading."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from abt.exceptions import EnvVarResolutionError, ProfileError
from abt.profiles import (
    CredentialResolver,
    EnvPublisher,
    ProfileLoader,
    ProfileTarget,
    RawProfileTarget,
    find_profiles_path,
    load_profile,
    load_profile_from_dict,
)
from abt.profiles.env_loader import load_target_from_env


def test_find_profiles_path_uses_project_root(tmp_path: Path) -> None:
    prof = tmp_path / "profiles.yaml"
    prof.write_text(
        yaml.dump(
            {
                "p": {
                    "target": "dev",
                    "outputs": {
                        "dev": {
                            "model_id": "openai:gpt-4o-mini",
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text("profile: p\n", encoding="utf-8")
    assert find_profiles_path(tmp_path) == prof.resolve()


def test_find_profiles_path_missing_raises(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: p\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="No profiles.yaml"):
        find_profiles_path(tmp_path)


def test_find_profiles_path_missing_hints_how_to_create_one(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: p\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError) as exc_info:
        find_profiles_path(tmp_path)
    message = str(exc_info.value)
    assert str(tmp_path.resolve() / "profiles.yaml") in message
    assert "abt init" in message


def test_profile_loader_malformed_yaml_names_file_line_and_column(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: p\n", encoding="utf-8")
    prof = tmp_path / "profiles.yaml"
    prof.write_text("p:\n  target: [\n", encoding="utf-8")
    with pytest.raises(ProfileError) as exc_info:
        ProfileLoader().load(tmp_path)
    assert exc_info.value.code == "E_INVALID_PROFILES_YAML"
    assert exc_info.value.exit_code == 2
    assert str(prof.resolve()) in exc_info.value.message
    assert "line 3, column 1" in exc_info.value.message
    assert "<unicode string>" not in exc_info.value.message


def test_find_profiles_path_explicit_dir_without_file_does_not_fall_back(tmp_path: Path) -> None:
    """A mistyped --profiles-dir must not silently pick up the project's own profiles.yaml."""
    (tmp_path / "profiles.yaml").write_text("p: {}\n", encoding="utf-8")
    missing = tmp_path / "typo"
    with pytest.raises(FileNotFoundError, match="--profiles-dir"):
        find_profiles_path(tmp_path, missing)


def test_find_profiles_path_explicit_dir_wins(tmp_path: Path) -> None:
    (tmp_path / "profiles.yaml").write_text("p: {}\n", encoding="utf-8")
    explicit = tmp_path / "other"
    explicit.mkdir()
    (explicit / "profiles.yaml").write_text("q: {}\n", encoding="utf-8")
    assert find_profiles_path(tmp_path, explicit) == (explicit / "profiles.yaml").resolve()


def test_load_profile_minimal(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump(
            {
                "dev": {
                    "target": "t1",
                    "outputs": {
                        "t1": {
                            "model_id": "openai:gpt-4o-mini",
                            "temperature": 0.1,
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    pt = load_profile(tmp_path, publish_env=False)
    assert isinstance(pt, ProfileTarget)
    assert pt.model_id == "openai:gpt-4o-mini"
    assert pt.temperature == pytest.approx(0.1)


def test_profile_loader_returns_raw_without_resolving_placeholders(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump(
            {
                "dev": {
                    "target": "t1",
                    "outputs": {
                        "t1": {
                            "type": "openai",
                            "model_id": "{{ env_var('MY_MODEL') }}",
                            "temperature": 0.2,
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    raw = ProfileLoader().load(tmp_path)
    assert isinstance(raw, RawProfileTarget)
    assert raw.output_block["model_id"] == "{{ env_var('MY_MODEL') }}"
    assert raw.profile_name == "dev"
    assert raw.target_name == "t1"


def test_load_profile_from_dict_minimal() -> None:
    pt = load_profile_from_dict(
        {"model_id": "openai:gpt-4o-mini", "temperature": 0.15},
        publish_env=False,
    )
    assert pt.model_id == "openai:gpt-4o-mini"
    assert pt.temperature == pytest.approx(0.15)


def test_load_profile_from_dict_resolves_env_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_INLINE_MODEL_TEST", "resolved-model-id")
    pt = load_profile_from_dict(
        {"type": "openai", "model_id": "{{ env_var('ABT_INLINE_MODEL_TEST') }}"},
        publish_env=False,
    )
    assert pt.model_id == "resolved-model-id"


def test_credential_resolver_missing_env_var_raises(tmp_path: Path) -> None:
    """No default and the var is unset: fail loud, not silently left unresolved."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "type": "openai",
            "model_id": "{{ env_var('UNKNOWN_VAR_XYZ') }}",
        },
    )
    with pytest.raises(EnvVarResolutionError) as exc_info:
        CredentialResolver().resolve(raw)
    assert exc_info.value.code == "E_ENV_VAR_MISSING"


def test_credential_resolver_resolves_env_var_jinja(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``{{ env_var('NAME') }}`` reads NAME from the environment."""
    monkeypatch.setenv("ABT_ENV_VAR_JINJA_TEST", "resolved-via-jinja")
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "{{ env_var('ABT_ENV_VAR_JINJA_TEST') }}"},
    )
    pt = CredentialResolver().resolve(raw)
    assert pt.model_id == "resolved-via-jinja"


def test_credential_resolver_env_var_jinja_uses_default(tmp_path: Path) -> None:
    """``{{ env_var('NAME', 'default') }}`` falls back when NAME is unset."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "{{ env_var('ABT_ENV_VAR_JINJA_UNSET', 'openai:gpt-4o-mini') }}"},
    )
    pt = CredentialResolver().resolve(raw)
    assert pt.model_id == "openai:gpt-4o-mini"


def test_credential_resolver_env_var_jinja_missing_raises(tmp_path: Path) -> None:
    """No default and the var is unset: fail loud, not silently left unresolved."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "{{ env_var('ABT_ENV_VAR_JINJA_UNSET') }}"},
    )
    with pytest.raises(EnvVarResolutionError) as exc_info:
        CredentialResolver().resolve(raw)
    assert exc_info.value.code == "E_ENV_VAR_MISSING"


def test_credential_resolver_env_var_jinja_in_credentials_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``{{ env_var(...) }}`` resolves inside nested credentials/env blocks too."""
    monkeypatch.setenv("ABT_ENV_VAR_JINJA_SLACK", "xoxb-jinja")
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "model_id": "openai:gpt-4o-mini",
            "credentials": {"slack": {"bot_token": "{{ env_var('ABT_ENV_VAR_JINJA_SLACK') }}"}},
            "env": {"GITHUB_MCP_TOKEN": "{{ env_var('ABT_ENV_VAR_JINJA_SLACK') }}"},
        },
    )
    pt = CredentialResolver().resolve(raw)
    assert pt.get_credentials("slack") == {"bot_token": "xoxb-jinja"}
    assert pt.env == {"GITHUB_MCP_TOKEN": "xoxb-jinja"}


def test_credential_resolver_env_var_jinja_malformed_template_raises(tmp_path: Path) -> None:
    """Malformed env_var(...) syntax in a profiles.yaml string fails loud, not silently."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "{{ env_var('UNCLOSED'"},
    )
    with pytest.raises(EnvVarResolutionError) as exc_info:
        CredentialResolver().resolve(raw)
    assert exc_info.value.code == "E_ENV_VAR_TEMPLATE"


def test_credential_resolver_passes_through_timeout_and_max_retries(tmp_path: Path) -> None:
    """``timeout`` and ``max_retries`` from YAML flow through to the ProfileTarget."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "model_id": "bedrock_converse:anthropic.claude-v2",
            "timeout": 15,
            "max_retries": 3,
        },
    )
    pt = CredentialResolver().resolve(raw)
    assert pt.timeout == pytest.approx(15.0)
    assert pt.max_retries == 3


def test_credential_resolver_omits_temperature_when_absent(tmp_path: Path) -> None:
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "model_id": "openai:gpt-4o-mini",
        },
    )
    pt = CredentialResolver().resolve(raw)
    assert pt.temperature is None


def test_credential_resolver_omits_timeout_and_max_retries_when_absent(tmp_path: Path) -> None:
    """Absent fields stay ``None`` so the provider default is preserved downstream."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "model_id": "bedrock_converse:anthropic.claude-v2",
        },
    )
    pt = CredentialResolver().resolve(raw)
    assert pt.timeout is None
    assert pt.max_retries is None


def test_env_publisher_writes_to_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    """``EnvPublisher`` mutates ``os.environ`` directly; restore so other tests are isolated."""
    old = os.environ.get("ABT_PROFILE_STAGE_TEST")
    monkeypatch.delenv("ABT_PROFILE_STAGE_TEST", raising=False)
    try:
        pt = ProfileTarget(
            type="openai",
            model_id="m",
            region="",
            temperature=0.0,
            max_tokens=1,
            env={"ABT_PROFILE_STAGE_TEST": "1"},
        )
        EnvPublisher().publish(pt)
        assert os.environ.get("ABT_PROFILE_STAGE_TEST") == "1"
    finally:
        if old is None:
            os.environ.pop("ABT_PROFILE_STAGE_TEST", None)
        else:
            os.environ["ABT_PROFILE_STAGE_TEST"] = old


def test_load_target_from_env_returns_none_without_matching_vars() -> None:
    assert load_target_from_env("dev") is None


def test_load_target_from_env_matches_lowercase_target_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``<TARGET>`` segment matches regardless of the case it was set with."""
    monkeypatch.setenv("ABT_TARGET__dev__MODEL_ID", "openai:gpt-4o-mini")

    raw = load_target_from_env("dev")

    assert raw is not None
    assert raw.output_block["model_id"] == "openai:gpt-4o-mini"


def test_load_profile_file_wins_warns_even_with_lowercase_env_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Shadow warning fires even when the env var's target segment is lowercase."""
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump({"dev": {"target": "t1", "outputs": {"t1": {"model_id": "openai:gpt-4o-mini"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ABT_TARGET__t1__MODEL_ID", "openai:should-be-ignored")

    with caplog.at_level("WARNING"):
        pt = load_profile(tmp_path, target="t1", publish_env=False)

    assert pt.model_id == "openai:gpt-4o-mini"
    assert "ABT_TARGET__T1__" in caplog.text


def test_load_profile_pure_env_no_profiles_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No profiles.yaml anywhere: the target is built entirely from ABT_TARGET__DEV__* vars."""
    monkeypatch.setenv("ABT_TARGET__DEV__MODEL_ID", "openai:gpt-4o-mini")
    monkeypatch.setenv("ABT_TARGET__DEV__REGION", "eu-central-1")
    monkeypatch.setenv("ABT_TARGET__DEV__CREDENTIALS__SLACK__BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("ABT_TARGET__DEV__ENV__GITHUB_MCP_TOKEN", "ghp-test")
    monkeypatch.setenv("ABT_TARGET__DEV__MODEL_KWARGS__TOP_P", "0.9")

    pt = load_profile(tmp_path, target="dev", publish_env=False)

    assert pt.model_id == "openai:gpt-4o-mini"
    assert pt.region == "eu-central-1"
    assert pt.get_credentials("slack") == {"bot_token": "xoxb-test"}
    assert pt.env == {"GITHUB_MCP_TOKEN": "ghp-test"}
    assert pt.model_kwargs == {"top_p": "0.9"}


def test_load_profile_env_fallback_when_file_missing_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """profiles.yaml exists but has no ``staging`` target: env fills the gap."""
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump({"dev": {"target": "t1", "outputs": {"t1": {"model_id": "openai:gpt-4o-mini"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ABT_TARGET__STAGING__MODEL_ID", "openai:gpt-4o")

    pt = load_profile(tmp_path, target="staging", publish_env=False)

    assert pt.model_id == "openai:gpt-4o"


def test_load_profile_file_wins_over_env_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """profiles.yaml has the target: file value is used, env value is ignored, warning logged."""
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump({"dev": {"target": "t1", "outputs": {"t1": {"model_id": "openai:gpt-4o-mini"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ABT_TARGET__T1__MODEL_ID", "openai:should-be-ignored")

    with caplog.at_level("WARNING"):
        pt = load_profile(tmp_path, target="t1", publish_env=False)

    assert pt.model_id == "openai:gpt-4o-mini"
    assert "ABT_TARGET__T1__" in caplog.text


def test_load_target_from_env_malformed_grammar_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing the field segment under CREDENTIALS is a structural error, not silently ignored."""
    monkeypatch.setenv("ABT_TARGET__DEV__CREDENTIALS__SLACK", "xoxb-test")

    with pytest.raises(ProfileError) as exc_info:
        load_target_from_env("dev")

    assert exc_info.value.code == "E_PROFILE_ENV_MALFORMED"


def test_load_profile_no_file_no_env_raises_original_error(tmp_path: Path) -> None:
    """Neither profiles.yaml nor matching env vars exist: the original error is unchanged."""
    with pytest.raises(FileNotFoundError, match="No profiles.yaml"):
        load_profile(tmp_path, target="dev", publish_env=False)


def _raw_with_two_namespaces_one_broken(tmp_path: Path) -> RawProfileTarget:
    """``slack`` resolves fine; ``atlassian`` references an unset env var with no default."""
    return RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "model_id": "openai:gpt-4o-mini",
            "credentials": {
                "slack": {"bot_token": "xoxb-fine"},
                "atlassian": {"api_token": "{{ env_var('ABT_SCOPE_TEST_UNSET_ATLASSIAN_TOKEN') }}"},
            },
            "env": {
                "GITHUB_MCP_TOKEN": "ghp-fine",
                "MONTECARLO_MCP_TOKEN": "{{ env_var('ABT_SCOPE_TEST_UNSET_MONTECARLO_TOKEN') }}",
            },
        },
    )


def test_credential_resolver_required_namespaces_none_resolves_everything(tmp_path: Path) -> None:
    """``required_namespaces=None`` (no selector) is the full-project compile path — unchanged."""
    raw = _raw_with_two_namespaces_one_broken(tmp_path)
    with pytest.raises(EnvVarResolutionError):
        CredentialResolver().resolve(raw, required_namespaces=None, required_env_vars=None)


def test_credential_resolver_skips_unrequired_broken_namespace(tmp_path: Path) -> None:
    """A selector that only needs ``slack`` succeeds even though ``atlassian`` is broken."""
    raw = _raw_with_two_namespaces_one_broken(tmp_path)
    pt = CredentialResolver().resolve(raw, required_namespaces=frozenset({"slack"}), required_env_vars=frozenset())
    assert pt.get_credentials("slack") == {"bot_token": "xoxb-fine"}
    assert pt.get_credentials("atlassian") == {}
    # A working, non-required env var still comes through (best-effort) — only the
    # broken, non-required one is dropped.
    assert pt.env == {"GITHUB_MCP_TOKEN": "ghp-fine"}


def test_credential_resolver_working_namespace_available_even_when_not_required(tmp_path: Path) -> None:
    """A namespace nothing declared "required" (e.g. a workflow source/exposure a
    selected agent doesn't own via its own tools) must still resolve if it works —
    dispatch-time ``get_credentials`` calls for it must not silently get {}."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={
            "model_id": "openai:gpt-4o-mini",
            "credentials": {"slack": {"bot_token": "xoxb-fine"}},
        },
    )
    pt = CredentialResolver().resolve(raw, required_namespaces=frozenset(), required_env_vars=frozenset())
    assert pt.get_credentials("slack") == {"bot_token": "xoxb-fine"}


def test_credential_resolver_raises_when_required_namespace_missing_entirely(tmp_path: Path) -> None:
    """Required namespace absent from profiles.yaml entirely: a clear, scoped error, not silence."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "openai:gpt-4o-mini", "credentials": {"slack": {"bot_token": "xoxb-fine"}}},
    )
    with pytest.raises(EnvVarResolutionError) as exc_info:
        CredentialResolver().resolve(raw, required_namespaces=frozenset({"github"}), required_env_vars=frozenset())
    assert exc_info.value.code == "E_PROFILE_MISSING_NAMESPACE"
    assert "github" in str(exc_info.value)


def test_credential_resolver_raises_when_required_namespace_broken(tmp_path: Path) -> None:
    """A selector that needs the broken ``atlassian`` namespace still fails, clearly."""
    raw = _raw_with_two_namespaces_one_broken(tmp_path)
    with pytest.raises(EnvVarResolutionError):
        CredentialResolver().resolve(raw, required_namespaces=frozenset({"atlassian"}), required_env_vars=frozenset())


def test_credential_resolver_skips_unrequired_broken_env_var(tmp_path: Path) -> None:
    """A broken ``env:`` key outside required_env_vars is dropped, not allowed to fail the whole
    resolve — a working key outside the required set is still resolved and published, best-effort."""
    raw = _raw_with_two_namespaces_one_broken(tmp_path)
    pt = CredentialResolver().resolve(
        raw, required_namespaces=frozenset(), required_env_vars=frozenset({"GITHUB_MCP_TOKEN"})
    )
    assert pt.env == {"GITHUB_MCP_TOKEN": "ghp-fine"}


def test_credential_resolver_raises_when_required_env_var_broken(tmp_path: Path) -> None:
    raw = _raw_with_two_namespaces_one_broken(tmp_path)
    with pytest.raises(EnvVarResolutionError):
        CredentialResolver().resolve(
            raw, required_namespaces=frozenset(), required_env_vars=frozenset({"MONTECARLO_MCP_TOKEN"})
        )


def test_credential_resolver_model_config_always_resolved_regardless_of_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """model_id/region/etc are not namespace/env-var scoped — every run needs them."""
    monkeypatch.setenv("ABT_SCOPE_TEST_MODEL_ID", "openai:gpt-4o-mini")
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "{{ env_var('ABT_SCOPE_TEST_MODEL_ID') }}"},
    )
    pt = CredentialResolver().resolve(raw, required_namespaces=frozenset(), required_env_vars=frozenset())
    assert pt.model_id == "openai:gpt-4o-mini"


def test_credential_resolver_records_target_name(tmp_path: Path) -> None:
    """The resolved ``outputs.<name>`` key reaches the profile so the compile banner can show it."""
    raw = RawProfileTarget(
        profile_name="dev",
        target_name="t1",
        output_block={"model_id": "openai:gpt-4o-mini"},
    )
    assert CredentialResolver().resolve(raw).target_name == "t1"
