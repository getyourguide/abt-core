"""Integration checks for config.compaction → middleware_declarations (no live LLM)."""

from __future__ import annotations

import shutil

import pytest
import yaml

from abt.infra.config.settings import reset_settings


@pytest.mark.integration
def test_type_smoke_agent_has_compaction_when_yaml_enabled(
    type_smoke_root,
    build_type_smoke_config,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    _patch_runtime_deps,
) -> None:
    """Copy type_smoke project, enable compaction in abt.yaml middleware, assert config carries it."""
    root = tmp_path / "proj"
    shutil.copytree(type_smoke_root, root, dirs_exist_ok=True)
    abt = root / "abt.yaml"
    data = yaml.safe_load(abt.read_text(encoding="utf-8")) or {}
    cfg_block = data.setdefault("config", {})
    # Insert compaction into the project's existing middleware list rather than
    # replacing it outright — wholesale replacement drops the ordering-safe
    # placeholders (e.g. model_call_limit: {}) the real project relies on, and
    # this test compiles the *whole* project (not just contract-smoke-leaf), so
    # an incomplete list can break unrelated workflows' merged ordering. Must
    # precede loop_detection/token_budget/rubric, so insert right after collapse.
    existing_middleware = cfg_block.get("middleware") or []
    insert_at = next(
        (i + 1 for i, e in enumerate(existing_middleware) if next(iter(e)) == "collapse"),
        0,
    )
    cfg_block["middleware"] = [
        *existing_middleware[:insert_at],
        {"compaction": {"trigger": 84_000, "keep_messages": 18}},
        *existing_middleware[insert_at:],
    ]
    abt.write_text(yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False), encoding="utf-8")

    monkeypatch.delenv("ABT_COMPACTION_ENABLED", raising=False)
    reset_settings()

    cfg = build_type_smoke_config(root, "contract-smoke-leaf")
    compaction_entries = [e for e in cfg.middleware_declarations if "compaction" in e]
    assert compaction_entries
    assert compaction_entries[0]["compaction"]["trigger"] == 84_000
    assert compaction_entries[0]["compaction"]["keep_messages"] == 18


@pytest.mark.integration
def test_type_smoke_compaction_disabled_without_yaml(
    type_smoke_root,
    build_type_smoke_config,
    monkeypatch: pytest.MonkeyPatch,
    _patch_runtime_deps,
) -> None:
    monkeypatch.delenv("ABT_COMPACTION_ENABLED", raising=False)
    reset_settings()
    cfg = build_type_smoke_config(type_smoke_root, "contract-smoke-leaf")
    compaction_entries = [e for e in cfg.middleware_declarations if "compaction" in e]
    assert not compaction_entries
