"""Unit tests for standalone transformer discovery and :func:`~abt.core.compose.run_transformers`."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from abt.core.compose import run_transformers
from abt.exceptions import ManifestError
from abt.profiles.models import ProfileTarget
from abt.transformers.discovery import discover_transformers
from abt.transformers.logging import log_workflow_transformer
from abt.transformers.registry import (
    TransformBlockedError,
    all_registered_transformer_provider_names,
    resolve_transformer_provider,
)

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


@dataclass(frozen=True)
class _Transformer:
    """Duck-typed stand-in for the adapter ``run_transformers`` consumes (see ``abt.exposures.firing``)."""

    unique_id: str
    name: str
    type: str
    credentials_ns: str = ""
    config: dict[str, Any] = field(default_factory=dict)
    prompt_template: str | None = None
    model_id: str | None = None
    temperature: float | None = None


def test_log_workflow_transformer_unified_format(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="abt.transformers.logging"):
        log_workflow_transformer("begin", name="check_ok", transformer_type="assert", input_preview="PREFIX_OK_SUFFIX")
    assert "[WORKFLOW_TRANSFORMER] begin" in caplog.text
    assert "name='check_ok'" in caplog.text
    assert "type='assert'" in caplog.text


def test_resolve_builtin_llm_rewrite() -> None:
    assert resolve_transformer_provider("llm_rewrite") is not None
    assert resolve_transformer_provider("assert") is not None
    assert "llm_guard" in all_registered_transformer_provider_names()


def _discover_one(tmp_path: Path, **transformer_fields: object):
    transformers_dir = tmp_path / "transformers"
    transformers_dir.mkdir(parents=True, exist_ok=True)
    body = {"name": "x", "type": "regex_replace", **transformer_fields}
    (transformers_dir / "x.yaml").write_text(yaml.safe_dump(body), encoding="utf-8")
    resources = discover_transformers(transformers_dir, project_name="p", project_root=tmp_path)
    return resources["x"]


def test_discover_transformer_missing_type_rejected(tmp_path: Path) -> None:
    (tmp_path / "transformers").mkdir()
    (tmp_path / "transformers" / "x.yaml").write_text(yaml.safe_dump({"name": "x"}), encoding="utf-8")
    with pytest.raises(ManifestError, match="missing required 'type'"):
        discover_transformers(tmp_path / "transformers", project_name="p", project_root=tmp_path)


def test_discover_transformer_invalid_config_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="invalid config"):
        _discover_one(tmp_path, config="not-a-mapping")


def test_discover_transformer_llm_rewrite_keeps_prompt_ref_unresolved(tmp_path: Path) -> None:
    """Compile time only records the raw ``prompt:`` stem; resolution against a discovered
    prompt file happens lazily at dispatch (``exposures.firing._TransformerAdapter``), not here —
    see module docstring on why standalone transformers don't get a wire-time compile step."""
    tr = _discover_one(tmp_path, type="llm_rewrite", prompt="rewrite_instr")
    assert tr.prompt_ref == "rewrite_instr"


def test_discover_transformer_llm_rewrite_accepts_inline_system_prompt(tmp_path: Path) -> None:
    tr = _discover_one(tmp_path, type="llm_rewrite", system_prompt="Rewrite this. Be terse.")
    assert tr.system_prompt == "Rewrite this. Be terse."
    assert tr.prompt_ref is None


def test_discover_transformer_prompt_and_system_prompt_together_rejected(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="both 'prompt' and 'system_prompt'"):
        _discover_one(tmp_path, type="llm_rewrite", prompt="rewrite_instr", system_prompt="inline text")


def test_run_transformers_empty_returns_text() -> None:
    prof = ProfileTarget(type="openai", model_id="gpt-4o-mini", region="")
    out = run_transformers(
        {},
        text="hello",
        profile=prof,
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=False,
    )
    assert out == "hello"


def test_run_transformers_dry_run_appends_stub() -> None:
    tr = _Transformer(
        unique_id="transformer.t.wl.x",
        name="x",
        type="regex_replace",
        config={"pattern": "a", "replacement": "b"},
    )
    prof = ProfileTarget(type="openai", model_id="gpt-4o-mini", region="")
    out = run_transformers(
        {"x": tr},
        text="abc",
        profile=prof,
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=True,
    )
    assert "abc" in out
    assert "dry-run" in out
    assert "regex_replace" in out


def test_run_transformers_chains_regex_replace() -> None:
    a = _Transformer(
        unique_id="transformer.t.wl.a",
        name="a",
        type="regex_replace",
        config={"pattern": "a", "replacement": "X"},
    )
    b = _Transformer(
        unique_id="transformer.t.wl.b",
        name="b",
        type="regex_replace",
        config={"pattern": "b", "replacement": "Y"},
    )
    prof = ProfileTarget(type="openai", model_id="gpt-4o-mini", region="")
    out = run_transformers(
        {"first": a, "second": b},
        text="ab",
        profile=prof,
        project_root=Path("/tmp"),
        providers_dir=None,
        dry_run=False,
    )
    assert out == "XY"


def test_run_transformers_propagates_transform_blocked() -> None:
    tr = _Transformer(
        unique_id="transformer.t.wl.p",
        name="p",
        type="pii_redact",
        config={"types": ["email"], "strategy": "block"},
    )
    prof = ProfileTarget(type="openai", model_id="gpt-4o-mini", region="")
    with pytest.raises(TransformBlockedError):
        run_transformers(
            {"p": tr},
            text="Contact a@b.com",
            profile=prof,
            project_root=Path("/tmp"),
            providers_dir=None,
            dry_run=False,
        )


# NOTE: agent-grain transformer application is covered
# in test_exposures_firing.py, which exercises abt.exposures.firing._run_agent_transformers
# directly (normal apply, TransformBlockedError, TransformSkippedError).
