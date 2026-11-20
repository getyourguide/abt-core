"""Unit tests for ``abt.context`` (Jinja context callables and resolver helpers)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from jinja2 import UndefinedError

from abt.artifacts import compile_manifest
from abt.context import ContextNamespace, EnvVarError, extract_source_refs, render_prompt, render_prompt_context_only
from abt.context.namespace import resolve_context_mode
from abt.context.resolver import (
    ContextRef,
    _fetch_external_with_retry,
    _resolve_external,
    _run_with_timeout,
    resolve_context_content,
    topo_sort_local_contexts,
)


def test_extract_source_refs_invalid_jinja_raises() -> None:
    with pytest.raises(ValueError, match="Invalid Jinja template while extracting source"):
        extract_source_refs("{{ source('a' }}")


def test_context_namespace_sequential_no_max_chars_inlines_full_content() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False)
    out = render_prompt_context_only("{{ context.local('x') }}", context_namespace=ns)
    assert "hello world" in out
    assert "content_path:" not in out
    assert "note:" not in out


def test_render_prompt_context_only_freezes_source_calls_to_literal_syntax() -> None:
    ns = ContextNamespace({}, has_file_tools=False)
    body = "X={{ source('slack_thread') }}"
    out = render_prompt_context_only(body, context_namespace=ns)
    assert out == body


def test_render_prompt_context_only_freezes_upstream_calls_instead_of_crashing() -> None:
    ns = ContextNamespace({}, has_file_tools=False)
    result = render_prompt_context_only("Ticket: {{ upstream('jira_ticket') }}", context_namespace=ns)
    assert result == "Ticket: {{ upstream('jira_ticket') }}"


def test_context_namespace_sequential_no_max_chars_large_body_inlines_fully() -> None:
    big = "x" * 15_000
    ns = ContextNamespace({"huge": big}, has_file_tools=False)
    out = render_prompt_context_only("{{ context.local('huge') }}", context_namespace=ns)
    assert big in out
    assert "content_path:" not in out


def test_context_namespace_sequential_with_max_chars() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False)
    out = render_prompt_context_only(
        "{{ context.local('x', max_chars=5) }}",
        context_namespace=ns,
    )
    assert "hello" in out
    assert "note: content truncated" in out


def test_context_namespace_deep_uses_local_provider_content_path_without_writing() -> None:
    ns = ContextNamespace({"doc": "body"}, has_file_tools=True)
    out = render_prompt_context_only("{{ context.local('doc', description='d') }}", context_namespace=ns)
    assert "content_path: /workspace/context/local/doc.md" in out


def test_context_namespace_deep_uses_s3_provider_content_path_without_writing() -> None:
    ns = ContextNamespace({"obj": "s3-bytes"}, has_file_tools=True)
    out = render_prompt_context_only(
        "{{ context.s3('obj', bucket='b', key='k', description='d') }}",
        context_namespace=ns,
    )
    assert "content_path: /workspace/context/s3/obj.md" in out


def test_context_namespace_deep_uses_confluence_provider_content_path_without_writing() -> None:
    ns = ContextNamespace({"wiki": "# Page\n"}, has_file_tools=True)
    out = render_prompt_context_only(
        "{{ context.confluence('wiki', page_id='1', space='S', description='d') }}",
        context_namespace=ns,
    )
    assert "content_path: /workspace/context/confluence/wiki.md" in out


def test_context_namespace_deep_uses_github_provider_content_path_without_writing() -> None:
    ns = ContextNamespace({"readme": "# Readme\n"}, has_file_tools=True)
    out = render_prompt_context_only(
        "{{ context.github('readme', repo='o/r', path='README.md', ref='main', description='d') }}",
        context_namespace=ns,
    )
    assert "content_path: /workspace/context/github/readme.md" in out


def test_context_namespace_nested_name_uses_safe_stem_in_content_path() -> None:
    ns = ContextNamespace({"data/thing": "z"}, has_file_tools=True)
    out = render_prompt_context_only("{{ context.local('data/thing') }}", context_namespace=ns)
    assert "content_path: /workspace/context/local/data_thing.md" in out


def test_render_prompt_strict_undefined_for_unknown_variables() -> None:
    with pytest.raises(UndefinedError):
        render_prompt("{{ bogus }}")


def test_render_prompt_rejects_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rendered body lands in manifest.json, compiled/ and the docs site, so no env value may reach it."""
    monkeypatch.setenv("ABT_TEST_PROMPT_FLAG", "canary-value")
    with pytest.raises(EnvVarError, match="env_var\\('ABT_TEST_PROMPT_FLAG'\\) is not allowed") as exc:
        render_prompt("X={{ env_var('ABT_TEST_PROMPT_FLAG') }}")
    assert "canary-value" not in str(exc.value)
    assert "var(" in str(exc.value)


def test_render_prompt_context_only_rejects_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_PROMPT_FLAG", "canary-value")
    ns = ContextNamespace({}, has_file_tools=False)
    with pytest.raises(EnvVarError, match="is not allowed"):
        render_prompt_context_only("X={{ env_var('ABT_TEST_PROMPT_FLAG', 'd') }}", context_namespace=ns)


def test_render_prompt_keeps_env_var_in_a_code_span() -> None:
    assert render_prompt("Write `{{ env_var('X') }}` in YAML.") == "Write `{{ env_var('X') }}` in YAML."


def test_topo_sort_local_contexts_cycle() -> None:
    with pytest.raises(ValueError, match="Circular"):
        topo_sort_local_contexts(local_names={"a", "b"}, edges={"a": {"b"}, "b": {"a"}})


def test_context_ref_local_provider() -> None:
    r = ContextRef(provider="local", name="foo/bar", kwargs={})
    assert r.name == "foo/bar"


def test_resolve_external_unsupported_provider_raises(tmp_path: Path) -> None:
    ref = ContextRef(provider="ftp", name="n", kwargs={})
    with pytest.raises(ValueError, match="No context provider registered"):
        _resolve_external(ref, tmp_path)


def test_run_with_timeout_propagates_contextvars() -> None:
    """Worker threads must see ContextVar-backed runtime (e.g. Confluence creds)."""
    from abt import runtime_context as rc
    from abt.profiles import ProfileTarget
    from abt.project import ProjectConfig

    prof = ProfileTarget(model_id="openai:m", region="", temperature=0.0, max_tokens=100)
    cfg = ProjectConfig()

    def read_profile_model_id() -> str:
        return rc.get_profile().model_id

    try:
        rc.set_runtime(prof, cfg)
        assert _run_with_timeout(read_profile_model_id, {}, timeout=5.0) == "openai:m"
    finally:
        rc.reset_runtime()


def test_fetch_external_with_retry_succeeds_after_transient_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"n": 0}

    def fake_run(_fn: object, _kwargs: dict, _timeout: float) -> str:
        calls["n"] += 1
        if calls["n"] < 2:
            raise OSError("transient")
        return "fetched-body"

    monkeypatch.setattr("abt.context.resolver._run_with_timeout", fake_run)
    ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
    assert _fetch_external_with_retry(ref, tmp_path) == "fetched-body"
    assert calls["n"] == 2


def test_fetch_external_with_retry_raises_after_max_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def always_fail(_fn: object, _kwargs: dict, _timeout: float) -> str:
        raise ConnectionError("down")

    monkeypatch.setattr("abt.context.resolver._run_with_timeout", always_fail)
    ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
    with pytest.raises(ConnectionError):
        _fetch_external_with_retry(ref, tmp_path)


def test_fetch_external_with_retry_does_not_retry_valueerror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def raise_validation(_fn: object, _kwargs: dict, _timeout: float) -> str:
        calls["n"] += 1
        raise ValueError("invalid bucket")

    monkeypatch.setattr("abt.context.resolver._run_with_timeout", raise_validation)
    ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
    with pytest.raises(ValueError, match="invalid bucket"):
        _fetch_external_with_retry(ref, tmp_path)
    assert calls["n"] == 1


def test_resolve_external_adds_note_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def always_fail(_fn: object, _kwargs: dict, _timeout: float) -> str:
        raise OSError("network")

    monkeypatch.setattr("abt.context.resolver._run_with_timeout", always_fail)
    ref = ContextRef(provider="s3", name="myctx", kwargs={"bucket": "b", "key": "k"})
    with pytest.raises(OSError) as exc_info:
        _resolve_external(ref, tmp_path)
    notes = getattr(exc_info.value, "__notes__", None) or []
    assert any("provider='s3'" in n and "name='myctx'" in n for n in notes)


def test_compile_manifest_resolves_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "agents").mkdir()
    fm = {"description": "d"}
    body = "Intro.\n\n{{ context.local('note', max_chars=80, description='Doc') }}\n"
    (tmp_path / "agents" / "agent.md").write_text("---\n" + yaml.safe_dump(fm) + "---\n\n" + body)
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "note.md").write_text("# Title\n" + ("paragraph " * 20))
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    m = compile_manifest(tmp_path)
    assert len(m.contexts) == 1
    assert m.contexts[0].name == "note"
    sp = m.agents["agent"].system_prompt
    assert "--- context: note ---" in sp
    assert "Title" in sp
    assert "paragraph" in sp
    assert (tmp_path / "target" / "context" / "local" / "note.md").is_file()


def test_resolve_context_content_external_triggers_activate_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt import runtime_context
    from abt.profiles import ProfileTarget
    from abt.project import ProjectConfig

    # Root ``tests/conftest.py`` sets ABT_MOCK_EXTERNAL_CONTEXT=1; this test needs the real resolver path.
    monkeypatch.delenv("ABT_MOCK_EXTERNAL_CONTEXT", raising=False)

    def _no_profile() -> None:
        raise RuntimeError("no profile")

    monkeypatch.setattr(runtime_context, "get_profile", _no_profile)
    activated: list[Path] = []

    def _activate(root: Path) -> None:
        activated.append(root.resolve())
        runtime_context.set_runtime(
            ProfileTarget(model_id="openai:m", credentials={}, env={}),
            ProjectConfig(),
        )

    monkeypatch.setattr(runtime_context, "activate_project", _activate)
    monkeypatch.setattr(
        "abt.context.resolver._resolve_external",
        lambda ref, project_root, **_: "external-body",
    )
    try:
        ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
        assert resolve_context_content(ref, tmp_path) == "external-body"
        assert activated == [tmp_path.resolve()]
    finally:
        runtime_context.reset_runtime()


def test_resolve_context_content_mock_external_env_stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt import runtime_context
    from abt.context.resolver import resolve_context_content

    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    called: list[object] = []
    monkeypatch.setattr(runtime_context, "activate_project", lambda r: called.append(r))
    ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
    out = resolve_context_content(ref, tmp_path)
    assert "[MOCK]" in out
    assert "s3:n" in out
    assert "Do NOT attempt to fetch" in out
    assert called == []


def test_resolve_context_content_external_skips_activate_when_profile_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt import runtime_context
    from abt.profiles import ProfileTarget
    from abt.project import ProjectConfig

    monkeypatch.delenv("ABT_MOCK_EXTERNAL_CONTEXT", raising=False)

    runtime_context.set_runtime(
        ProfileTarget(model_id="openai:m", credentials={}, env={}),
        ProjectConfig(),
    )
    activated: list[Path] = []
    monkeypatch.setattr(runtime_context, "activate_project", lambda r: activated.append(r))
    monkeypatch.setattr(
        "abt.context.resolver._resolve_external",
        lambda ref, project_root, **_: "ok",
    )
    try:
        ref = ContextRef(provider="s3", name="n", kwargs={"bucket": "b", "key": "k"})
        assert resolve_context_content(ref, tmp_path) == "ok"
        assert activated == []
    finally:
        runtime_context.reset_runtime()


# --- context_mode tests ---


def test_context_namespace_mode_lazy_omits_content() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False, default_mode="lazy")
    out = render_prompt_context_only("{{ context.local('x', description='desc') }}", context_namespace=ns)
    assert "hello world" not in out
    assert "description: desc" in out


def test_context_namespace_mode_lazy_with_file_tools_shows_path() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=True, default_mode="lazy")
    out = render_prompt_context_only("{{ context.local('x') }}", context_namespace=ns)
    assert "hello world" not in out
    assert "content_path:" in out


def test_context_namespace_mode_full_inlines_everything() -> None:
    big = "x" * 15_000
    ns = ContextNamespace({"huge": big}, has_file_tools=True, default_mode="full")
    out = render_prompt_context_only("{{ context.local('huge') }}", context_namespace=ns)
    assert big in out
    assert "content_path:" not in out


def test_context_namespace_mode_full_ignores_max_chars() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False, default_mode="full")
    out = render_prompt_context_only("{{ context.local('x', max_chars=3) }}", context_namespace=ns)
    assert "hello world" in out
    assert "truncated" not in out


def test_context_namespace_call_site_mode_overrides_default() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False, default_mode="lazy")
    out = render_prompt_context_only("{{ context.local('x', mode='full') }}", context_namespace=ns)
    assert "hello world" in out


def test_context_namespace_call_site_lazy_overrides_full_default() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False, default_mode="full")
    out = render_prompt_context_only("{{ context.local('x', mode='lazy', description='d') }}", context_namespace=ns)
    assert "hello world" not in out
    assert "description: d" in out


def test_context_namespace_call_site_auto_overrides_lazy_default() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False, default_mode="lazy")
    out = render_prompt_context_only("{{ context.local('x', mode='auto') }}", context_namespace=ns)
    assert "hello world" in out


def test_context_namespace_call_site_mode_normalizes_case_and_whitespace() -> None:
    ns = ContextNamespace({"x": "hello world"}, has_file_tools=False, default_mode="lazy")
    out = render_prompt_context_only("{{ context.local('x', mode=' Full ') }}", context_namespace=ns)
    assert "hello world" in out


def test_context_ref_extraction_ignores_mode_kwarg_for_consistency() -> None:
    """mode= is rendering-only; two agents with different modes for same context must not conflict."""
    from abt.context.jinja_refs import extract_context_refs

    body_a = "{{ context.local('x', mode='lazy', description='d') }}"
    body_b = "{{ context.local('x', mode='full', description='d') }}"
    refs_a = extract_context_refs(body_a)
    refs_b = extract_context_refs(body_b)
    assert refs_a == refs_b


def test_resolve_context_mode_project_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_CONTEXT_MODE", "full")
    assert resolve_context_mode("lazy") == "lazy"


def test_resolve_context_mode_env_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_CONTEXT_MODE", "full")
    assert resolve_context_mode(None) == "full"


def test_resolve_context_mode_defaults_to_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_CONTEXT_MODE", raising=False)
    assert resolve_context_mode(None) == "auto"
