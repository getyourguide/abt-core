"""Tests for the general_purpose_subagent toggle.

Covers:
- ProjectConfig parsing from abt.yaml
- AgentSpecCore frontmatter field
- resolve_general_purpose_enabled resolver logic
- _harness_overrides context manager in agent_factory
- create_agent_from_config only activates the context manager when general_purpose_enabled is False
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from deepagents.backends import StateBackend

from abt.project import ProjectConfig
from abt.runtime.agent_factory import _harness_overrides
from abt.runtime.agent_spec import AgentSpecCore
from abt.runtime.config import AgentConfig

# ---------------------------------------------------------------------------
# ProjectConfig parsing
# ---------------------------------------------------------------------------


def test_project_config_general_purpose_false(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  general_purpose_subagent: false\n",
        encoding="utf-8",
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.general_purpose_subagent is False


def test_project_config_general_purpose_true(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "config:\n  general_purpose_subagent: true\n",
        encoding="utf-8",
    )
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.general_purpose_subagent is True


def test_project_config_general_purpose_absent_returns_none(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config:\n  min_offload_chars: 5000\n", encoding="utf-8")
    cfg = ProjectConfig.from_abt_yaml(tmp_path)
    assert cfg.general_purpose_subagent is None


def test_project_config_general_purpose_non_bool_is_error(tmp_path: Path) -> None:
    from abt.exceptions import ProjectConfigError

    (tmp_path / "abt.yaml").write_text('config:\n  general_purpose_subagent: "sometimes"\n', encoding="utf-8")
    with pytest.raises(ProjectConfigError, match="general_purpose_subagent"):
        ProjectConfig.from_abt_yaml(tmp_path)


# ---------------------------------------------------------------------------
# AgentSpecCore frontmatter field
# ---------------------------------------------------------------------------


def test_agent_spec_general_purpose_subagent_field_parses_false() -> None:
    spec = AgentSpecCore.model_validate(
        {
            "name": "my-agent",
            "description": "Test agent",
            "general_purpose_subagent": False,
        }
    )
    assert spec.general_purpose_subagent is False


def test_agent_spec_general_purpose_subagent_field_defaults_none() -> None:
    spec = AgentSpecCore.model_validate(
        {
            "name": "my-agent",
            "description": "Test agent",
        }
    )
    assert spec.general_purpose_subagent is None


# ---------------------------------------------------------------------------
# resolve_general_purpose_enabled
# ---------------------------------------------------------------------------


def _make_node(gp: bool | None) -> SimpleNamespace:
    """Minimal stub that satisfies resolve_general_purpose_enabled."""
    return SimpleNamespace(general_purpose_subagent=gp)


def test_resolver_agent_false_wins_over_project_none() -> None:
    from abt.runtime.agent_build.feature_settings import resolve_general_purpose_enabled

    node = _make_node(False)
    assert resolve_general_purpose_enabled(node, project_default=None) is False


def test_resolver_agent_false_wins_over_project_true() -> None:
    from abt.runtime.agent_build.feature_settings import resolve_general_purpose_enabled

    node = _make_node(False)
    assert resolve_general_purpose_enabled(node, project_default=True) is False


def test_resolver_agent_true_wins_over_project_false() -> None:
    from abt.runtime.agent_build.feature_settings import resolve_general_purpose_enabled

    node = _make_node(True)
    assert resolve_general_purpose_enabled(node, project_default=False) is True


def test_resolver_agent_none_falls_back_to_project_false() -> None:
    from abt.runtime.agent_build.feature_settings import resolve_general_purpose_enabled

    node = _make_node(None)
    assert resolve_general_purpose_enabled(node, project_default=False) is False


def test_resolver_both_none_returns_none() -> None:
    from abt.runtime.agent_build.feature_settings import resolve_general_purpose_enabled

    node = _make_node(None)
    assert resolve_general_purpose_enabled(node, project_default=None) is None


# ---------------------------------------------------------------------------
# _harness_overrides
# ---------------------------------------------------------------------------


def test_harness_overrides_patch_only_the_given_model_and_restore() -> None:
    import deepagents.graph as deepagents_graph
    from deepagents import HarnessProfile

    original = deepagents_graph._harness_profile_for_model
    model, other = MagicMock(name="model"), MagicMock(name="other")
    base = HarnessProfile(system_prompt_suffix="sentinel")
    with patch.object(deepagents_graph, "_harness_profile_for_model", lambda m, spec: base):
        patched_lookup = deepagents_graph._harness_profile_for_model
        with _harness_overrides(model, disable_general_purpose=True, exclude_summarization=True):
            profile = deepagents_graph._harness_profile_for_model(model, None)
            assert profile.general_purpose_subagent.enabled is False
            assert "SummarizationMiddleware" in profile.excluded_middleware
            assert profile.system_prompt_suffix == "sentinel", "other profile fields are kept"
            assert deepagents_graph._harness_profile_for_model(other, None) is base
        assert deepagents_graph._harness_profile_for_model is patched_lookup
    assert deepagents_graph._harness_profile_for_model is original


def test_concurrent_harness_overrides_each_see_their_own_and_restore() -> None:
    """Two threads building at once: each sees only its own override, the lookup ends restored."""
    import threading
    import time

    import deepagents.graph as deepagents_graph

    original = deepagents_graph._harness_profile_for_model
    models = {"gp_off": MagicMock(name="gp_off"), "no_summary": MagicMock(name="no_summary")}
    seen: dict[str, tuple[bool | None, bool]] = {}
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def _build(key: str) -> None:
        try:
            start.wait()
            with _harness_overrides(
                models[key], disable_general_purpose=key == "gp_off", exclude_summarization=key == "no_summary"
            ):
                time.sleep(0.05)  # hold the override while the other thread tries to install its own
                own = deepagents_graph._harness_profile_for_model(models[key], None)
                other_key = next(k for k in models if k != key)
                other = deepagents_graph._harness_profile_for_model(models[other_key], None)
                assert other == original(models[other_key], None), "another model's lookup is untouched"
                gp = own.general_purpose_subagent
                seen[key] = (gp.enabled if gp else None, "SummarizationMiddleware" in own.excluded_middleware)
        except BaseException as exc:  # surfaced in the main thread below
            errors.append(exc)

    threads = [threading.Thread(target=_build, args=(key,)) for key in models]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors, errors
    assert seen["gp_off"] == (False, False)
    assert seen["no_summary"][1] is True and seen["no_summary"][0] is not False
    assert deepagents_graph._harness_profile_for_model is original


def test_harness_overrides_noop_without_overrides() -> None:
    import deepagents.graph as deepagents_graph

    original = deepagents_graph._harness_profile_for_model
    with _harness_overrides(MagicMock(), disable_general_purpose=False, exclude_summarization=False):
        assert deepagents_graph._harness_profile_for_model is original


# ---------------------------------------------------------------------------
# create_agent_from_config — override activation
# ---------------------------------------------------------------------------


def _make_subagent_config(general_purpose_enabled: bool | None) -> AgentConfig:
    return AgentConfig(
        name="test-sup",
        system_prompt="You are a supervisor.",
        subagents=[MagicMock()],
        general_purpose_enabled=general_purpose_enabled,
    )


def _overrides_for(cfg: AgentConfig, tmp_path: Path, model: object = None) -> MagicMock:
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    with (
        patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()),
        patch("abt.runtime.agent_factory.get_model", return_value=model or MagicMock()),
        patch("abt.runtime.agent_factory._backend", return_value=StateBackend()),
        patch("abt.runtime.agent_factory._harness_overrides") as mock_ctx,
    ):
        from abt.runtime.agent_factory import create_agent_from_config

        create_agent_from_config(cfg, run_results_dir=run_dir)
    return mock_ctx


def test_create_agent_from_config_disables_gp_with_the_built_model(tmp_path: Path) -> None:
    sentinel_model = MagicMock(name="sentinel_model")
    mock_ctx = _overrides_for(_make_subagent_config(general_purpose_enabled=False), tmp_path, sentinel_model)
    mock_ctx.assert_called_once_with(sentinel_model, disable_general_purpose=True, exclude_summarization=False)


def test_create_agent_from_config_keeps_gp_when_none_or_true(tmp_path: Path) -> None:
    for enabled in (None, True):
        mock_ctx = _overrides_for(_make_subagent_config(general_purpose_enabled=enabled), tmp_path)
        assert mock_ctx.call_args.kwargs["disable_general_purpose"] is False


def test_create_agent_from_config_stamps_agent_name_on_deep_agent_path(tmp_path: Path) -> None:
    """resolve_interactive_interrupt() reads `_abt_agent_name` off the compiled
    graph to populate ConfirmationRequest.agent_name — the deep-agent
    (subagents) path must stamp it same as the non-subagent path does."""
    cfg = _make_subagent_config(general_purpose_enabled=None)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    fake_agent = MagicMock()

    with (
        patch("abt.runtime.agent_factory.create_deep_agent", return_value=fake_agent),
        patch("abt.runtime.agent_factory.get_model", return_value=MagicMock()),
        patch("abt.runtime.agent_factory._backend", return_value=StateBackend()),
    ):
        from abt.runtime.agent_factory import create_agent_from_config

        result = create_agent_from_config(cfg, run_results_dir=run_dir)

    assert result._abt_agent_name == "test-sup"
