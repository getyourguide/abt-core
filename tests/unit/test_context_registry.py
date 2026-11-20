"""Tests for pluggable context providers (registry + Jinja extraction)."""

from __future__ import annotations

from pathlib import Path

from abt.context import extract_context_refs
from abt.context.refs import ContextRef
from abt.context.registry import resolve_context_provider


def test_resolve_builtin_confluence_github_and_s3() -> None:
    assert resolve_context_provider("confluence") is not None
    assert resolve_context_provider("github") is not None
    assert resolve_context_provider("s3") is not None
    assert resolve_context_provider("no_such_provider") is None


def test_project_context_provider_overrides_builtin(tmp_path: Path) -> None:
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "custom.py").write_text(
        """
from __future__ import annotations

from abt.context.registry import context_provider


class _CustomS3:
    def fetch(self, *, ref, project_root):
        return "from-project-plugin"

    def source_string(self, ref):
        return "custom-s3-label"


custom_s3 = _CustomS3()
context_provider("s3")(custom_s3)
""",
        encoding="utf-8",
    )

    resolved = resolve_context_provider("s3", providers_dir=providers_dir)
    assert resolved is not None
    ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
    assert resolved.fetch(ref=ref, project_root=tmp_path) == "from-project-plugin"


def test_extract_refs_sees_project_provider_method(tmp_path: Path) -> None:
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "plug.py").write_text(
        """
from __future__ import annotations

from abt.context.registry import context_provider


class _P:
    def fetch(self, *, ref, project_root):
        return "z"

    def source_string(self, ref):
        return "z"


p = _P()
context_provider("snowflake")(p)
""",
        encoding="utf-8",
    )

    body = '{{ context.snowflake("ctx1", warehouse="w") }}'
    ctx = extract_context_refs(body, providers_dir=providers_dir)
    assert len(ctx) == 1
    assert ctx[0].provider == "snowflake"
    assert ctx[0].name == "ctx1"
    assert ctx[0].kwargs.get("warehouse") == "w"


def test_extract_refs_ignores_unknown_context_method_without_project_plugin() -> None:
    body = '{{ context.not_a_real_provider_yet("x") }}'
    ctx = extract_context_refs(body, providers_dir=None)
    assert ctx == []
