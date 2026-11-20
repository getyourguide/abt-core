"""Text a ``var()`` produces is never evaluated as a template at run time."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from jinja2.exceptions import SecurityError, UndefinedError

from abt.artifacts import compile_manifest
from abt.context import VarCallable, render_prompt_override
from abt.context.io_config_template import (
    deferred_config_paths,
    render_config_tree,
    render_runtime_config_tree,
    render_runtime_config_value,
)
from abt.core.compose import _expand_retriever_query_template, render_upstream_refs
from abt.core.orchestrator import RunResult
from abt.exposures.dispatcher import dispatch_exposure
from abt.profiles import ProfileTarget
from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations
from abt.sources import fetch_source_payload

_PAYLOAD = "{{ env_var('ABT_TEST_SECRET') }}"
_ESCAPE = "{{ cycler.__init__.__globals__ }}"
_UPSTREAM = "{{ upstream('n') }}"


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_SECRET", "s3cret-" + "value")
    monkeypatch.setenv("ABT_TEST_LEGIT", "legit-" + "value")


def _project(root: Path) -> None:
    for d in ("agents", "sources", "exposures", "workflows", "providers"):
        (root / d).mkdir()
    (root / "agents" / "a.md").write_text("---\ndescription: d\n---\nHi {{ var('who', 'x') }}.\n")
    (root / "agents" / "mw.md").write_text(
        "---\ndescription: d\nmiddleware:\n  - model_rate_limit:\n      requests_per_minute: 5\n"
        "      scope: \"{{ var('a', 'x') }}{{ var('b', 'y') }}\"\n---\nHi {{ var('a', 'x') }} {{ var('b', 'y') }}.\n"
    )
    (root / "sources" / "s.yaml").write_text(
        "name: s\ntype: echo_cfg\nrequires_credentials: false\nconfig:\n"
        "  text: \"who={{ var('who', 'x') }}\"\n"
        "  legit: \"tok={{ env_var('ABT_TEST_LEGIT') }}\"\n"
        "  nested:\n    items:\n      - \"n={{ var('who', 'x') }}\"\n"
    )
    (root / "exposures" / "e.yaml").write_text(
        "name: e\ntype: local\nconfig:\n  path: \"out_{{ var('who', 'x') }}.md\"\n"
        "  token: \"{{ env_var('ABT_TEST_LEGIT') }}\"\n"
    )
    (root / "workflows" / "w.yaml").write_text("description: w\nedges:\n  - [START, s]\n  - [s, e]\n  - [e, END]\n")
    (root / "providers" / "echo.py").write_text(
        "from abt.sources.registry import source_provider\n\n"
        "@source_provider('echo_cfg')\n"
        "def echo(*, credentials, config):\n"
        "    return '|'.join([config['text'], config['legit'], config['nested']['items'][0]])\n"
    )


def _compile(root: Path, **cli_vars: str):
    return compile_manifest(root, cli_vars=cli_vars, live=False, use_partial_parse=False)


@pytest.mark.parametrize("payload", [_PAYLOAD, _ESCAPE])
def test_source_config_renders_only_the_env_var_strings(tmp_path: Path, payload: str) -> None:
    _project(tmp_path)
    manifest = _compile(tmp_path, who=payload)
    src = manifest.sources["s"]
    assert src.deferred_config == (("legit",), ("nested", "items", 0))

    with patch("abt.sources.get_project_config", return_value=MagicMock(source_fetch_timeout_seconds=60.0)):
        got = fetch_source_payload(
            src,
            var_callable=VarCallable({"who": payload}),
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
            providers_dir=tmp_path / "providers",
        )

    assert got == f"who={payload}|tok=legit-value|n={payload}"


def test_exposure_config_renders_only_the_env_var_strings(tmp_path: Path) -> None:
    _project(tmp_path)
    (tmp_path / "exposures" / "e.yaml").write_text(
        'name: e\ntype: local\nconfig:\n  path: "' + str(tmp_path) + "/{{ var('who', 'x') }}.md\"\n"
    )
    exposure = _compile(tmp_path, who=_PAYLOAD).exposures["e"]
    assert exposure.deferred_config == ()

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=RunResult(ok=True, text="body"),
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
            var_callable=VarCallable({"who": _PAYLOAD}),
            providers_dir=None,
        )
    )

    assert (tmp_path / f"{_PAYLOAD}.md").read_text(encoding="utf-8") == "body"


def test_split_var_cannot_build_a_template_in_middleware(tmp_path: Path) -> None:
    """Neither value is template syntax alone; their concatenation is, and still renders as plain text."""
    _project(tmp_path)
    manifest = _compile(tmp_path, a="{", b="{ env_var('ABT_TEST_SECRET') }}")
    decls = _resolve_middleware_declarations(manifest.agents["mw"], manifest.project_config)
    assert {"model_rate_limit": {"requests_per_minute": 5, "scope": "{{ env_var('ABT_TEST_SECRET') }}"}} in decls


def test_middleware_text_without_template_syntax_still_renders(tmp_path: Path) -> None:
    _project(tmp_path)
    manifest = _compile(tmp_path, a="team", b="{curly}")
    decls = _resolve_middleware_declarations(manifest.agents["mw"], manifest.project_config)
    assert {"model_rate_limit": {"requests_per_minute": 5, "scope": "team{curly}"}} in decls


@pytest.mark.parametrize(
    "value",
    ["{{ x }}", "{% if 1 %}", "{#c#}", '{{"a":1}}', "{% endraw %}{{ 7*7 }}", 'it\'s {{ "q" }}', "back\\slash {{"],
)
def test_middleware_renders_a_var_value_as_the_text_it_is(value: str) -> None:
    cfg = [{"m": {"scope": "<{{ var('v') }}>", "n": "{{ var('v') }}{{ var('v') }}"}}]
    compiled = render_config_tree(
        cfg, var_callable=VarCallable({"v": value}), coerce_scalars=True, inert_var_output=True
    )
    assert render_runtime_config_tree(compiled, coerce_scalars=True) == [
        {"m": {"scope": f"<{value}>", "n": value + value}}
    ]


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("{{ var('v') | length }}", 6),
        ("{{ var('v') == '{team}' }}", True),
        ("{% if var('v').startswith('{') %}y{% endif %}", "y"),
    ],
)
def test_middleware_expressions_compute_on_the_var_value_itself(expr: str, expected: Any) -> None:
    compiled = render_config_tree(
        {"x": expr}, var_callable=VarCallable({"v": "{team}"}), coerce_scalars=True, inert_var_output=True
    )
    assert render_runtime_config_tree(compiled, coerce_scalars=True) == {"x": expected}


def test_a_computed_result_that_forms_template_syntax_is_inert_in_middleware() -> None:
    compiled = render_config_tree(
        {"x": "{{ var('a') ~ var('b') | upper }}"},
        var_callable=VarCallable({"a": "{", "b": "{ x }}"}),
        inert_var_output=True,
    )
    assert render_runtime_config_tree(compiled) == {"x": "{{ X }}"}


def test_middleware_text_the_operator_wrote_is_left_alone() -> None:
    compiled = render_config_tree(
        {"scope": "{% raw %}{{x}}{% endraw %}-{{ var('v') }}"},
        var_callable=VarCallable({"v": "ok"}),
        inert_var_output=True,
    )
    assert compiled == {"scope": "{{x}}-ok"}


def test_values_split_over_two_vars_are_inert_in_middleware() -> None:
    cfg = {"scope": "{{ var('a') }}{{ var('b') }}"}
    compiled = render_config_tree(
        cfg, var_callable=VarCallable({"a": "{", "b": "{ env_var('X') }}"}), inert_var_output=True
    )
    assert render_runtime_config_tree(compiled) == {"scope": "{{ env_var('X') }}"}


def test_deferred_config_paths_lists_what_compile_left_for_run_time() -> None:
    cfg = {
        "a": "{{ var('x') }}",
        "b": "{{ env_var('E') }}",
        "c": {"d": "{% if env_var('E') %}y{% endif %}", "e": ["{{ var('z') }}", "plain"]},
    }
    assert deferred_config_paths(cfg, nested_templates=True) == (("b",), ("c", "d"), ("c", "e", 0))
    assert deferred_config_paths(cfg, nested_templates=False) == (("b",), ("c", "d"))


def test_runtime_tree_tells_a_dict_key_from_a_list_index_and_renders_a_root_scalar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tpl = "{{ env_var('ABT_TEST_LEGIT') }}"
    cfg = {"0": tpl, "list": [tpl, tpl]}
    out = render_runtime_config_tree(cfg, paths=[("0",), ("list", 1)])
    assert out == {"0": "legit-value", "list": [tpl, "legit-value"]}
    assert render_runtime_config_tree(tpl, paths=[()]) == "legit-value"
    assert render_runtime_config_tree(tpl, paths=[]) == tpl


def test_config_templates_keep_what_the_sandbox_allows() -> None:
    from abt.context.io_config_template import render_io_config_value

    vc = VarCallable({"v": "a,b,c"})
    ok = "{% for p in var('v').split(',') %}{{ p | upper }}{% if not loop.last %}-{% endif %}{% endfor %}"
    assert render_io_config_value(ok, var_callable=vc, strict=True) == "A-B-C"
    assert render_io_config_value("{{ var('v').split(',')[1:] | join('+') }}", var_callable=vc) == "b+c"
    collect = "{% set items = [] %}{% for p in var('v').split(',') %}{% set _ = items.append(p) %}{% endfor %}{{ items | join }}"
    assert render_io_config_value(collect, var_callable=vc) == "abc"
    with pytest.raises(SecurityError):
        render_io_config_value("{{ var.__class__ }}", var_callable=vc)


def test_runtime_render_is_sandboxed() -> None:
    with pytest.raises(SecurityError):
        render_runtime_config_value(_ESCAPE)


def test_prompt_override_is_sandboxed_and_has_no_env_var() -> None:
    with pytest.raises(SecurityError):
        render_prompt_override(_ESCAPE, var_callable=VarCallable({}))
    with pytest.raises(UndefinedError, match="env_var"):
        render_prompt_override(_PAYLOAD, var_callable=VarCallable({}))
    assert render_prompt_override("{% if 1 %}{{ var('x') }}{% endif %}", var_callable=VarCallable({"x": "ok"})) == "ok"


def test_retriever_query_does_not_expand_refs_found_in_the_task_text() -> None:
    query = _expand_retriever_query_template(
        "q: {{ task() }} / {{ var('v') }}",
        default_query="d",
        task_stub="{{ var('v') }} {{ upstream('n') }}",
        merged_vars={"v": "VV"},
        upstream_outputs={"n": "UP"},
    )
    assert query == "q: {{ var('v') }} {{ upstream('n') }} / VV"


def test_a_nested_var_supplied_only_at_run_time_still_compiles_and_renders(tmp_path: Path) -> None:
    _project(tmp_path)
    (tmp_path / "sources" / "s.yaml").write_text(
        "name: s\ntype: echo_cfg\nrequires_credentials: false\nconfig:\n  text: t\n  legit: l\n"
        "  nested:\n    items:\n      - \"{{ var('late') }}\"\n"
    )
    src = _compile(tmp_path).sources["s"]
    assert src.config["nested"]["items"] == ["{{ var('late') }}"]

    cfg = render_runtime_config_tree(src.config, var_callable=VarCallable({"late": "now"}), paths=src.deferred_config)

    assert cfg["nested"]["items"] == ["now"]


def test_ad_hoc_exposure_renders_var_once_and_defers_env_var() -> None:
    from abt.exposures.dispatcher import build_ad_hoc_exposure

    vc = VarCallable({"x": _PAYLOAD})
    plain = build_ad_hoc_exposure("local:out/{{ var('x') }}.md", var_callable=vc)
    assert plain.deferred_config == ()
    assert render_runtime_config_tree(plain.config, paths=plain.deferred_config) == {"path": f"out/{_PAYLOAD}.md"}

    both = build_ad_hoc_exposure("webhook:{{ env_var('ABT_TEST_LEGIT') }}/{{ var('x') }}", var_callable=vc)
    assert both.deferred_config == (("url",),)
    assert render_runtime_config_tree(both.config, paths=both.deferred_config) == {"url": f"legit-value/{_PAYLOAD}"}


def test_ad_hoc_exposure_without_a_var_callable_renders_everything_at_run_time() -> None:
    from abt.exposures.dispatcher import build_ad_hoc_exposure

    ex = build_ad_hoc_exposure("local:out/{{ var('x') }}.md")
    assert ex.deferred_config is None
    assert render_runtime_config_tree(ex.config, var_callable=VarCallable({"x": "1"}), paths=ex.deferred_config) == {
        "path": "out/1.md"
    }


def test_a_manifest_from_before_deferred_config_is_refused(tmp_path: Path) -> None:
    from abt.artifacts.io import load_manifest
    from abt.exceptions import ManifestError

    path = tmp_path / "manifest.json"
    path.write_text('{"metadata": {"schema_version": "v1"}}')
    with pytest.raises(ManifestError, match="abt compile"):
        load_manifest(path)


def test_retriever_query_does_not_rescan_a_var_value_for_upstream_refs() -> None:
    query = _expand_retriever_query_template(
        "q: {{ var('topic') }}",
        default_query="d",
        task_stub="",
        merged_vars={"topic": "{{ upstream('secret_node') }}"},
        upstream_outputs={"secret_node": "SECRET-OUTPUT"},
    )
    assert query == "q: {{ upstream('secret_node') }}"


def test_prompt_override_keeps_macro_imports_and_exposes_var_lookup_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "helpers.md").write_text("{% macro hi(n) %}hi {{ n }}{% endmacro %}")
    monkeypatch.setenv("ABT_MACROS_DIRS", str(tmp_path))
    vc = VarCallable({"token": "tok-value"})
    assert render_prompt_override("{% import 'helpers.md' as h %}{{ h.hi('a') }}", var_callable=vc) == "hi a"
    with pytest.raises(UndefinedError):
        render_prompt_override("{{ var.as_str_dict() }}", var_callable=vc)
    with pytest.raises(SecurityError):
        render_prompt_override("{{ var.__class__ }}", var_callable=vc)
    assert render_prompt_override("{{ var('token') }} {{ var('x', default='d') }}", var_callable=vc) == "tok-value d"


def test_prompt_override_macro_may_build_a_local_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "lists.md").write_text(
        "{% macro joined(a, b) %}{% set items = [] %}{% set _ = items.append(a) %}{% set _ = items.append(b) %}"
        "{{ items | join('+') }}{% endmacro %}"
    )
    monkeypatch.setenv("ABT_MACROS_DIRS", str(tmp_path))
    out = render_prompt_override("{% import 'lists.md' as l %}{{ l.joined('x', 'y') }}", var_callable=VarCallable({}))
    assert out == "x+y"


def _prompt_node_text(root: Path, **cli_vars: str) -> str:
    import asyncio

    from abt.commands.dispatch_run.compose_phase import build_prompt_node_renderer

    (root / "prompts").mkdir(exist_ok=True)
    (root / "prompts" / "p.md").write_text("Task: {{ var('q', 'none') }}\nContext: {{ upstream('jira_source') }}\n")
    manifest = _compile(root, **cli_vars)
    render = build_prompt_node_renderer(manifest=manifest)
    return asyncio.run(render("p", {"jira_source": "FETCHED-OUTPUT"})).text


@pytest.mark.parametrize(
    "q",
    ["{{ upstream('jira_source') }}", "{{ source('jira_source') }}", "{{{ upstream('jira_source') }}", "x {"],
)
def test_a_var_cannot_pull_in_a_predecessor_output(tmp_path: Path, q: str) -> None:
    _project(tmp_path)
    task, context = _prompt_node_text(tmp_path, q=q).splitlines()
    assert "FETCHED-OUTPUT" not in task
    assert context == "Context: FETCHED-OUTPUT"
    assert task.replace("\u200b", "") == f"Task: {q}"


def test_two_vars_cannot_join_into_a_predecessor_reference(tmp_path: Path) -> None:
    _project(tmp_path)
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "p.md").write_text("{{ var('a') }}{{ var('b') }}\n")
    manifest = _compile(tmp_path, a="{", b="{ upstream('jira_source') }}")
    text = manifest.prompts["p"].compiled_content
    assert "{{" not in text
    assert "FETCHED-OUTPUT" not in render_upstream_refs(text, {"jira_source": "FETCHED-OUTPUT"})


def test_a_prompt_override_var_cannot_pull_in_a_predecessor_output() -> None:
    text = render_prompt_override("{{ var('q') }} / {{ upstream('n') }}", var_callable=VarCallable({"q": _UPSTREAM}))
    assert render_upstream_refs(text, {"n": "OUT"}).replace("\u200b", "") == f"{_UPSTREAM} / OUT"


def test_plain_var_text_is_unchanged_by_the_reference_guard() -> None:
    assert render_prompt_override("{{ var('q') }}", var_callable=VarCallable({"q": 'a {b} c: {"k": 1}'})) == (
        'a {b} c: {"k": 1}'
    )


def test_a_cache_from_another_manifest_schema_is_not_served(tmp_path: Path) -> None:
    """The schema version alone retires caches written before ``deferred_config``: no separate cache revision."""
    import json

    _project(tmp_path)
    first = compile_manifest(tmp_path, live=False)
    assert compile_manifest(tmp_path, live=False).metadata.invocation_id == first.metadata.invocation_id

    meta_path = tmp_path / "target" / "partial_parse.meta.json"
    meta = json.loads(meta_path.read_text())
    meta["schema_version"] = "v1"
    meta_path.write_text(json.dumps(meta))

    assert compile_manifest(tmp_path, live=False).metadata.invocation_id != first.metadata.invocation_id


def test_values_are_untouched_in_agent_bodies_and_context_files() -> None:
    from abt.context import ContextNamespace, render_prompt, render_prompt_context_only

    value = '{{ ref(\'orders\') }} and {"k": {"j": 1}}'
    vc = VarCallable({"q": value})
    assert render_prompt("{{ var('q') }}", var_callable=vc) == value
    ns = ContextNamespace({}, has_file_tools=False, for_artifact=False)
    assert render_prompt_context_only("{{ var('q') }}", context_namespace=ns, var_callable=vc) == value
    assert (
        render_prompt_context_only("{{ var('q') }}", context_namespace=ns, var_callable=vc, guard_upstream_refs=True)
        != value
    )


@pytest.mark.parametrize(
    "ref",
    ["{{ upstream('n') }}", '{{upstream("n")}}', "{{ source( 'n' ) }}", "{{ upstream('n', 1) }}", "{{ other('n') }}"],
)
def test_retriever_query_matches_the_same_upstream_refs_as_the_prompt_expansion(ref: str) -> None:
    out = _expand_retriever_query_template(
        ref, default_query="d", task_stub="", merged_vars={}, upstream_outputs={"n": "OUT"}
    )
    assert (out == "OUT") == (render_upstream_refs(ref, {"n": "OUT"}) == "OUT")


def test_thread_key_override_renders_var_text_as_the_text_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.sources import SourceResource, get_source_thread_key

    monkeypatch.setenv("ABT_TEST_SECRET", "s3cret")
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="unregistered",
        credentials_ns="x",
        config={},
        thread_key_override="{{ var('thread_key') }}",
        source_path="s.yaml",
    )
    key = get_source_thread_key(
        src,
        var_callable=VarCallable({"thread_key": _PAYLOAD}),
        profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
    )
    assert key == _PAYLOAD


def test_var_text_next_to_an_env_var_expression_is_not_evaluated() -> None:
    kept = render_config_tree(
        {"x": "{{ var('payload') }}{{ env_var('ABT_TEST_LEGIT') }}"},
        var_callable=VarCallable({"payload": _PAYLOAD}),
        defer_env_var=True,
    )
    assert render_runtime_config_tree(kept) == {"x": f"{_PAYLOAD}legit-value"}
