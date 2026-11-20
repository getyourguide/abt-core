"""``manifest.project_config`` is the runtime's only view of ``abt.yaml`` (#2, #3, #6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.exceptions import ProjectConfigError

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_ABT_YAML = """\
name: p
vars:
  ch: C1
approvals:
  enabled: true
  store: {backend: memory}
config:
  recursion_limit: 77
  synthesis_model:
    model: "{{ var('synth') }}"
  middleware:
    - loop_detection: {warn_threshold: "{{ var('warn', 4) }}"}
  checkpoint: {backend: sqlite, config: {path: cp.sqlite}}
agents:
  a:
    config: {recursion_limit: 33}
"""


def _project(root: Path) -> Path:
    (root / "agents").mkdir()
    (root / "agents" / "a.md").write_text("---\ndescription: d\n---\nhi\n", encoding="utf-8")
    (root / "sources").mkdir()
    (root / "sources" / "thread.yaml").write_text(
        "name: thread\ntype: slack_thread\nconfig:\n"
        "  channel: \"{{ var('ch') }}\"\n  token: \"{{ env_var('ABT_TEST_SOURCE_SECRET') }}\"\n",
        encoding="utf-8",
    )
    (root / "abt.yaml").write_text(_ABT_YAML, encoding="utf-8")
    return root


def test_project_config_is_compiled_into_the_manifest(tmp_path: Path) -> None:
    m = compile_manifest(_project(tmp_path), use_partial_parse=False, cli_vars={"synth": "p:m", "warn": 9})
    pc = m.project_config
    assert pc.recursion_limit == 77
    assert pc.synthesis_model == {"model": "p:m"}
    assert pc.middleware == [{"loop_detection": {"warn_threshold": 9}}]  # --vars wins, coerced
    assert pc.checkpoint is not None and pc.checkpoint.backend == "sqlite"
    assert pc.approvals == {"enabled": True, "store": {"backend": "memory"}}
    assert pc.for_agent("a").recursion_limit == 33


def test_missing_var_in_config_fails_compile(tmp_path: Path) -> None:
    with pytest.raises(ProjectConfigError, match="synth"):
        compile_manifest(_project(tmp_path), use_partial_parse=False)


def test_runtime_reads_the_manifest_not_abt_yaml(tmp_path: Path) -> None:
    from abt.runtime.effective_config import ConfigResolver
    from abt.runtime.project_runtime import set_process_default_manifest

    root = _project(tmp_path)
    m = compile_manifest(root, use_partial_parse=False, cli_vars={"synth": "p:m"})
    (root / "abt.yaml").write_text(_ABT_YAML.replace("recursion_limit: 77", "recursion_limit: 5"))
    set_process_default_manifest(m)
    assert ConfigResolver(project_root=root).resolve_graph_recursion_limit() == 77


def test_source_env_var_secret_never_reaches_the_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TEST_SOURCE_SECRET", "s3cr3t-value")
    m = compile_manifest(_project(tmp_path), use_partial_parse=True, cli_vars={"synth": "p:m"})
    assert m.sources["thread"].config == {"channel": "C1", "token": "{{ env_var('ABT_TEST_SOURCE_SECRET') }}"}
    assert "s3cr3t-value" not in m.model_dump_json()
    assert "ABT_TEST_SOURCE_SECRET" not in m.metadata.env_vars  # deferred, not a compile input


def test_project_handler_env_var_secret_never_reaches_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ABT_TEST_HANDLER_SECRET", "s3cr3t-value")
    root = _project(tmp_path)
    (root / "handlers").mkdir()
    (root / "handlers" / "probe.py").write_text(
        "from abt.sdk import Handler\n\n\nclass SecretProbe(Handler):\n"
        "    def __init__(self, *, token: str) -> None:\n        self.token = token\n\n"
        "    def run(self, **context): ...\n",
        encoding="utf-8",
    )
    (root / "abt.yaml").write_text(
        _ABT_YAML.replace(
            "config:\n",
            "config:\n  handlers:\n    agent_defaults:\n      on_failure:\n"
            "        - SecretProbe: {token: \"{{ env_var('ABT_TEST_HANDLER_SECRET') }}\"}\n",
            1,
        )
    )
    m = compile_manifest(root, use_partial_parse=False, cli_vars={"synth": "p:m"})
    (ref,) = m.project_config.handlers.agent_defaults.on_failure
    assert ref.kwargs_rendered == {"token": "{{ env_var('ABT_TEST_HANDLER_SECRET') }}"}
    assert "s3cr3t-value" not in m.model_dump_json()


@pytest.mark.parametrize(
    "fail_fast",
    ["\"{{ env_var('ABT_TEST_HANDLER_FAIL_FAST', 'false') }}\"", "\"{{ var('ff') }}\""],
)
def test_templated_handler_fail_fast_is_rendered(tmp_path: Path, fail_fast: str) -> None:
    """Only the handler use-site kwargs skip the project-load render; ``fail_fast`` still renders
    (a raw non-empty string would coerce to ``True``)."""
    root = _project(tmp_path)
    (root / "abt.yaml").write_text(
        _ABT_YAML.replace("config:\n", f"config:\n  handlers:\n    fail_fast: {fail_fast}\n", 1).replace(
            "vars:\n", "vars:\n  ff: 'false'\n", 1
        )
    )
    m = compile_manifest(root, use_partial_parse=False, cli_vars={"synth": "p:m"})
    assert m.project_config.handlers.fail_fast is False


def test_agent_overlay_keeps_project_limits_it_does_not_set(tmp_path: Path) -> None:
    """An agent overlay that only sets ``middleware`` must not null the project's recursion limits,
    including after the manifest round-trips through JSON (every field then reads as "set")."""
    from abt.artifacts import WritableManifest

    root = tmp_path / "p"
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "a.md").write_text("---\ndescription: d\n---\nhi\n", encoding="utf-8")
    (root / "abt.yaml").write_text(
        "name: p\n"
        "config:\n  recursion_limit: 128\n  default_subagent_recursion_limit: 150\n"
        "agents:\n  a:\n    config:\n      middleware:\n        - model_call_limit:\n            max_model_calls: 30\n",
        encoding="utf-8",
    )
    m = compile_manifest(root, use_partial_parse=False)
    reloaded = WritableManifest.model_validate_json(m.model_dump_json())
    for pc in (m.project_config, reloaded.project_config):
        scoped = pc.for_agent("a")
        assert scoped.recursion_limit == 128
        assert scoped.default_subagent_recursion_limit == 150
        assert scoped.middleware == [{"model_call_limit": {"max_model_calls": 30}}]


def _middleware_project(root: Path, *, scoped: str) -> Path:
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "a.md").write_text("---\ndescription: d\n---\nhi\n", encoding="utf-8")
    (root / "abt.yaml").write_text(
        "name: p\n"
        "config:\n  middleware:\n"
        "    - tool_retry: {max_retries: 2}\n"
        "    - token_budget: {max_total_tokens: 500000}\n"
        "    - loop_detection: {warn_threshold: 5, critical_threshold: 10}\n"
        f"agents:\n  a:\n    config:\n      middleware:\n{scoped}",
        encoding="utf-8",
    )
    return root


def test_agent_overlay_middleware_merges_onto_project_stack(tmp_path: Path) -> None:
    """``agents.<name>.config.middleware`` overrides same-named entries field by field and inherits the
    rest of ``config.middleware`` — it must not replace the project stack wholesale."""
    root = _middleware_project(
        tmp_path / "p",
        scoped="        - loop_detection: {warn_threshold: 3}\n        - token_budget: {max_total_tokens: 800000}\n",
    )
    m = compile_manifest(root, use_partial_parse=False)
    assert m.project_config.for_agent("a").middleware == [
        {"tool_retry": {"max_retries": 2}},
        {"token_budget": {"max_total_tokens": 800000}},
        {"loop_detection": {"warn_threshold": 3, "critical_threshold": 10}},
    ]
    assert m.project_config.for_agent("other").middleware == m.project_config.middleware


def test_agent_overlay_middleware_is_ordered_by_constraints(tmp_path: Path) -> None:
    """An ``agents.<name>.config.middleware`` entry new to the overlay lands after the project's
    ``loop_detection`` in the merge; the stack the agent runs puts it back before it."""
    from abt.artifacts import resource_to_node
    from abt.runtime.agent_build.agent_config import _resolve_middleware_declarations

    root = _middleware_project(tmp_path / "p", scoped="        - model_call_limit: {max_model_calls: 5}\n")
    m = compile_manifest(root, use_partial_parse=False)
    node = resource_to_node(m.agents["a"], root)
    resolved = _resolve_middleware_declarations(node, m.project_config.for_agent("a"))
    names = [next(iter(e)) for e in resolved if "steering" not in e]  # framework default, ordered first
    assert names == ["tool_retry", "token_budget", "model_call_limit", "loop_detection"]


@pytest.mark.asyncio
async def test_package_tool_loading_reads_compiled_packages_not_abt_yaml(tmp_path: Path) -> None:
    """A ``config:`` ``var()`` supplied only via ``--vars`` must not crash tool loading at run time:
    ``config.packages`` comes from ``manifest.project_config``, never a fresh ``abt.yaml`` parse."""
    from abt.runtime.project_runtime import set_process_default_manifest
    from abt.runtime.tooling_resolver import ToolingResolver

    root = _project(tmp_path)
    pkg = root / ".abt_packages" / "abt-git-tools"
    pkg.parent.mkdir()
    pkg.symlink_to(Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools", target_is_directory=True)
    (root / "abt.yaml").write_text(
        _ABT_YAML.replace(
            "config:\n",
            "config:\n  routing_timeout_seconds: \"{{ var('rt') }}\"\n  packages:\n    abt-git-tools: {allow_writes: true}\n",
        ),
        encoding="utf-8",
    )
    m = compile_manifest(root, use_partial_parse=False, cli_vars={"synth": "p:m", "rt": 30})
    assert m.project_config.routing_timeout_seconds == 30
    set_process_default_manifest(m)
    resolver = ToolingResolver(
        tools_registry={"git_push": object()}, package_root=root, project_root=root, few_shots_dir=root
    )
    # Writes are allowed only by the compiled ``config.packages``; abt.yaml would raise on ``var('rt')``.
    tools = await resolver.aload_tools(["git__git_push"], agent_name="a", run_results_dir=root)
    assert len(tools) == 1


def test_loading_an_older_schema_manifest_fails_clearly(tmp_path: Path) -> None:
    """A v1 manifest has no ``project_config``; loading it with defaults would silently drop
    guardrails/checkpoint/approvals, so it must be rejected with a recompile hint."""
    import json

    from abt.artifacts import load_manifest, write_manifest
    from abt.exceptions import ManifestError

    m = compile_manifest(_project(tmp_path), use_partial_parse=False, cli_vars={"synth": "p:m"})
    path = write_manifest(m, tmp_path / "manifest.json")
    assert load_manifest(path).project_config.recursion_limit == 77
    data = json.loads(path.read_text())
    data["metadata"]["schema_version"] = "v0"
    del data["project_config"]
    path.write_text(json.dumps(data))
    with pytest.raises(ManifestError, match=r"schema v0.*reads v2.*abt compile"):
        load_manifest(path)


def test_bootstrap_with_manifest_override_never_parses_local_abt_yaml(tmp_path: Path) -> None:
    """``--manifest``: the provided manifest's compiled config is the run's config, even when the
    local abt.yaml would not parse without the compile's ``--vars``."""
    from abt.bootstrap import bootstrap_project
    from abt.runtime_context import get_project_config, reset_runtime

    root = _project(tmp_path)
    m = compile_manifest(root, use_partial_parse=False, cli_vars={"synth": "p:m"})
    try:
        with bootstrap_project(
            project_root=str(root), workspace=None, target=None, profiles_dir=None, manifest_override=m
        ) as boot:
            assert boot.manifest.project_config.recursion_limit == 77
            assert get_project_config().recursion_limit == 77
    finally:
        reset_runtime()
