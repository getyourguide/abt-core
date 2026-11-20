"""Focused unit tests for ``abt.runtime_context``."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from abt import runtime_context as rc
from abt.exceptions import ProfileError, ProjectConfigError
from abt.project import ProjectConfig


def test_reset_runtime_clears_globals() -> None:
    from abt.profiles import ProfileTarget

    p = ProfileTarget(model_id="openai:m", region="", temperature=0.0, max_tokens=100)
    cfg = ProjectConfig()
    rc.set_runtime(p, cfg)
    assert rc.get_profile() is p
    assert rc.get_project_config() is cfg
    rc.reset_runtime()
    with pytest.raises(ProfileError, match="No active profile"):
        rc.get_profile()
    with pytest.raises(ProjectConfigError, match="No active project config"):
        rc.get_project_config()


def test_activate_project_sets_runtime(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "dev:\n  target: t\n  outputs:\n    t:\n      model_id: openai:gpt-4o-mini\n",
        encoding="utf-8",
    )
    try:
        rc.activate_project(tmp_path)
        prof = rc.get_profile()
        assert prof.model_id == "openai:gpt-4o-mini"
    finally:
        rc.reset_runtime()


def test_activate_project_inline_dict_without_profiles_file(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    try:
        rc.activate_project(
            tmp_path,
            publish_profile_env=False,
            profile={
                "type": "openai",
                "model_id": "inline-model",
                "temperature": 0.3,
                "max_tokens": 500,
            },
        )
        prof = rc.get_profile()
        assert prof.model_id == "inline-model"
        assert prof.temperature == pytest.approx(0.3)
    finally:
        rc.reset_runtime()


def test_safe_activate_project_swallows_profile_key_mismatch(tmp_path: Path) -> None:
    """Project ``profiles.yaml`` without ``abt.yaml``'s ``profile:`` key must not break optional bootstrap."""
    (tmp_path / "abt.yaml").write_text(
        "profile: example\npaths:\n  agents: agents\n",
        encoding="utf-8",
    )
    (tmp_path / "profiles.yaml").write_text(
        yaml.safe_dump(
            {
                "other_profile": {
                    "target": "dev",
                    "outputs": {
                        "dev": {
                            "type": "openai",
                            "model_id": "gpt-4o-mini",
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    try:
        rc.safe_activate_project(tmp_path, publish_profile_env=False)
        with pytest.raises(ProfileError, match="No active profile"):
            rc.get_profile()
    finally:
        rc.reset_runtime()


def test_safe_activate_project_keeps_swallowing_an_unrelated_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a missing profiles.yaml is relabelled; any other FileNotFoundError stays tolerated."""
    (tmp_path / "profiles.yaml").write_text("example:\n  target: dev\n  outputs: {dev: {}}\n", encoding="utf-8")
    (tmp_path / "abt.yaml").write_text("profile: example\n", encoding="utf-8")

    def _boom(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("referenced.txt")

    monkeypatch.setattr(rc, "activate_project", _boom)
    try:
        rc.safe_activate_project(tmp_path, profiles_dir=tmp_path, publish_profile_env=False)
    finally:
        rc.reset_runtime()


def test_safe_activate_project_raises_for_explicit_profiles_dir_without_file(tmp_path: Path) -> None:
    """Profiles are optional for compile, but an explicit --profiles-dir that holds none is a typo."""
    (tmp_path / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    try:
        with pytest.raises(ProfileError, match="--profiles-dir") as exc_info:
            rc.safe_activate_project(tmp_path, profiles_dir=tmp_path / "typo", publish_profile_env=False)
        assert exc_info.value.code == "E_PROFILES_DIR_MISSING"
    finally:
        rc.reset_runtime()


def test_safe_activate_project_raises_for_unparsable_profiles_yaml(tmp_path: Path) -> None:
    """A profiles.yaml that exists but is not valid YAML is a typo, not an absent optional file."""
    (tmp_path / "abt.yaml").write_text("profile: example\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text("model_id: [\n", encoding="utf-8")
    try:
        with pytest.raises(ProfileError, match="line 2, column 1") as exc_info:
            rc.safe_activate_project(tmp_path, publish_profile_env=False)
        assert exc_info.value.code == "E_INVALID_PROFILES_YAML"
    finally:
        rc.reset_runtime()


def test_activate_project_inline_dict_overrides_profiles_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "dev:\n  target: t\n  outputs:\n    t:\n      type: openai\n      model_id: from-file\n",
        encoding="utf-8",
    )
    try:
        rc.activate_project(
            tmp_path,
            publish_profile_env=False,
            profile={"type": "openai", "model_id": "from-dict", "max_tokens": 2000},
        )
        assert rc.get_profile().model_id == "from-dict"
    finally:
        rc.reset_runtime()


def test_activate_project_profile_target_instance(tmp_path: Path) -> None:
    from abt.profiles import ProfileTarget

    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "dev:\n  target: t\n  outputs:\n    t:\n      type: openai\n      model_id: ignored\n",
        encoding="utf-8",
    )
    pt = ProfileTarget(
        model_id="openai:constructed",
        region="",
        temperature=0.0,
        max_tokens=100,
    )
    try:
        rc.activate_project(tmp_path, publish_profile_env=False, profile=pt)
        assert rc.get_profile() is pt
    finally:
        rc.reset_runtime()


def test_activate_project_with_patch_publish(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("abt.profiles._publish_env", lambda _e: None)
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        "dev:\n  target: t\n  outputs:\n    t:\n      type: openai\n      model_id: x\n",
        encoding="utf-8",
    )
    try:
        rc.activate_project(tmp_path)
        assert rc.get_profile().model_id == "x"
    finally:
        rc.reset_runtime()


async def test_asyncio_tasks_keep_isolated_runtime_profiles() -> None:
    """ContextVar-backed runtime: concurrent tasks must not clobber each other's profile."""
    from abt.profiles import ProfileTarget

    cfg = ProjectConfig()
    p_a = ProfileTarget(model_id="openai:model-a", region="", temperature=0.0, max_tokens=100)
    p_b = ProfileTarget(model_id="openai:model-b", region="", temperature=0.0, max_tokens=100)
    results: list[str] = []

    async def work(expected_id: str, prof: ProfileTarget) -> None:
        rc.set_runtime(prof, cfg)
        await asyncio.sleep(0.02)
        results.append(rc.get_profile().model_id)
        assert rc.get_profile().model_id == expected_id

    try:
        await asyncio.gather(work("openai:model-a", p_a), work("openai:model-b", p_b))
        assert set(results) == {"openai:model-a", "openai:model-b"}
    finally:
        rc.reset_runtime()


@pytest.mark.asyncio
async def test_contextvar_writes_in_to_thread_do_not_propagate_back_to_caller() -> None:
    """``asyncio.to_thread`` uses a copied context; ContextVar writes in the thread do not propagate to the caller task."""
    from abt.profiles import ProfileTarget

    cfg = ProjectConfig()
    p = ProfileTarget(model_id="openai:thread-only", region="", temperature=0.0, max_tokens=100)

    def set_in_thread() -> None:
        rc.set_runtime(p, cfg)

    try:
        await asyncio.to_thread(set_in_thread)
        with pytest.raises(ProfileError, match="No active profile"):
            rc.get_profile()
    finally:
        rc.reset_runtime()


def test_project_config_scope_binds_and_restores() -> None:
    """``project_config_scope`` binds a config for the block and restores the outer one, even on error."""
    rc.reset_runtime()
    outer, inner = ProjectConfig(recursion_limit=1), ProjectConfig(recursion_limit=2)
    rc.bind_project_config(outer)
    with rc.project_config_scope(inner):
        assert rc.active_project_config_or_none() is inner
    assert rc.active_project_config_or_none() is outer
    with pytest.raises(RuntimeError), rc.project_config_scope(inner):
        raise RuntimeError("boom")
    assert rc.active_project_config_or_none() is outer
    rc.reset_runtime()
    with rc.project_config_scope(inner):
        assert rc.active_project_config_or_none() is inner
    assert rc.active_project_config_or_none() is None


def _write_two_target_project(root: Path) -> None:
    (root / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (root / "profiles.yaml").write_text(
        "dev:\n  target: t1\n  outputs:\n    t1:\n      model_id: openai:gpt-4o-mini\n"
        "    t2:\n      model_id: openai:gpt-4o\n",
        encoding="utf-8",
    )


def test_safe_activate_project_returns_profile_with_resolved_target_name(tmp_path: Path) -> None:
    _write_two_target_project(tmp_path)
    try:
        default = rc.safe_activate_project(tmp_path, publish_profile_env=False)
        flagged = rc.safe_activate_project(tmp_path, publish_profile_env=False, target="t2")
    finally:
        rc.reset_runtime()
    assert default is not None
    assert default.target_name == "t1"
    assert flagged is not None
    assert flagged.target_name == "t2"


def test_safe_activate_project_returns_none_instead_of_the_previously_active_profile(tmp_path: Path) -> None:
    """A skipped activation must not look like the previous project's target (long-lived processes)."""
    _write_two_target_project(tmp_path)
    try:
        assert rc.safe_activate_project(tmp_path, publish_profile_env=False) is not None
        assert rc.safe_activate_project(tmp_path, publish_profile_env=False, target="missing") is None
    finally:
        rc.reset_runtime()


def test_activate_project_inline_profile_has_no_target_name(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    try:
        loaded = rc.activate_project(tmp_path, publish_profile_env=False, profile={"model_id": "inline-model"})
    finally:
        rc.reset_runtime()
    assert loaded.target_name == ""
