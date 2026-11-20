"""Unit tests for phased compile workflow orchestration."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts import compile_manifest
from abt.artifacts.compile_workflow import (
    CompileRequest,
    run_compile_workflow_with_context,
)
from abt.exceptions import ManifestError


def _minimal_project(root: Path) -> None:
    (root / "abt.yaml").write_text(
        yaml.safe_dump({"name": "p", "paths": {"agents": "agents"}}, sort_keys=False),
        encoding="utf-8",
    )
    agents = root / "agents"
    agents.mkdir(parents=True)
    (agents / "solo.md").write_text(
        "---\ndescription: d\n---\n\nYou are solo.\n",
        encoding="utf-8",
    )


def test_run_compile_workflow_with_context_populates_phases(tmp_path: Path) -> None:
    _minimal_project(tmp_path)
    req = CompileRequest(project_root=tmp_path)
    ctx = run_compile_workflow_with_context(req)
    assert ctx.discovery is not None
    assert "solo" in ctx.discovery.nodes
    assert ctx.selective is not None
    assert ctx.template_vars is not None
    assert ctx.context_phase is not None
    assert ctx.agents is not None
    assert ctx.wired is not None
    assert ctx.manifest is not None
    assert "solo" in ctx.manifest.agents
    assert ctx.manifest.metadata.project_name == tmp_path.name


def _project_with_jinja_output_config(root: Path) -> None:
    """Minimal agent-linked exposure whose config uses ``var()`` (compile-time Jinja)."""
    (root / "abt.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "exp_jinja",
                "vars": {"exp_label": "RENDERED-LABEL-99"},
                "paths": {
                    "agents": "agents",
                    "sources": "sources",
                    "exposures": "exposures",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (root / "sources").mkdir()
    (root / "sources" / "s.yaml").write_text(
        "name: s\ntype: slack_thread\ncredentials: slack\n",
        encoding="utf-8",
    )
    (root / "exposures").mkdir()
    (root / "exposures" / "e.yaml").write_text(
        "name: e\ntype: slack\ncredentials: slack\nadhoc_only: true\nconfig:\n  label: \"{{ var('exp_label') }}\"\n",
        encoding="utf-8",
    )
    (root / "prompts").mkdir()
    (root / "prompts" / "user_message.md").write_text("User message\n", encoding="utf-8")
    (root / "agents").mkdir()
    (root / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\nYou are a.\n",
        encoding="utf-8",
    )


def test_compile_manifest_propagates_rendered_output_config_to_manifest(tmp_path: Path) -> None:
    """Regression: exposure config Jinja is rendered at template-vars phase into ``config``."""
    _project_with_jinja_output_config(tmp_path)
    m = compile_manifest(tmp_path)
    ex = m.exposures["e"]
    assert ex.config.get("label") == "RENDERED-LABEL-99"


def _project_with_workflow_exposure(root: Path, *, wire_workflow: bool) -> None:
    """One agent, one exposure — reachable only via a workflow sink-node edge (never
    an ``agent.exposures:`` key). ``wire_workflow=False`` omits the edge
    entirely, leaving the exposure unreachable."""
    (root / "abt.yaml").write_text(
        yaml.safe_dump({"name": "p", "paths": {"agents": "agents"}}, sort_keys=False),
        encoding="utf-8",
    )
    (root / "agents").mkdir()
    (root / "agents" / "a.md").write_text("---\nname: a\ndescription: d\n---\n\nYou are a.\n", encoding="utf-8")
    (root / "exposures").mkdir()
    (root / "exposures" / "e.yaml").write_text("name: e\ntype: slack\ncredentials: slack\n", encoding="utf-8")
    if wire_workflow:
        (root / "workflows").mkdir()
        (root / "workflows" / "p.yaml").write_text(
            "edges:\n  - [START, a]\n  - [a, e]\n  - [e, END]\n", encoding="utf-8"
        )


def test_exposure_reachable_only_via_a_workflow_sink_node_compiles_cleanly(tmp_path: Path) -> None:
    _project_with_workflow_exposure(tmp_path, wire_workflow=True)
    m = compile_manifest(tmp_path)
    assert "e" in m.exposures


def test_exposure_in_no_workflow_and_not_adhoc_only_fails_compile(tmp_path: Path) -> None:
    import pytest

    _project_with_workflow_exposure(tmp_path, wire_workflow=False)
    with pytest.raises(Exception, match="unreachable"):
        compile_manifest(tmp_path)


def _project_with_test_suite(root: Path, *, tests_yaml: str) -> None:
    _minimal_project(root)
    (root / "abt.yaml").write_text(
        yaml.safe_dump({"name": "p", "paths": {"agents": "agents", "tests": "tests"}}, sort_keys=False),
        encoding="utf-8",
    )
    (root / "tests").mkdir()
    (root / "tests" / "solo.yaml").write_text(tests_yaml, encoding="utf-8")


def test_test_suite_for_a_known_agent_compiles_cleanly(tmp_path: Path) -> None:
    _project_with_test_suite(
        tmp_path,
        tests_yaml="agents:\n  - agent: solo\n    tests:\n      - name: t\n        prompt: hi\n        contains: [hi]\n",
    )
    assert "solo" in compile_manifest(tmp_path).agents


def test_test_suite_for_an_unknown_agent_fails_compile_with_a_hint(tmp_path: Path) -> None:
    _project_with_test_suite(
        tmp_path,
        tests_yaml="agents:\n  - agent: sol\n    tests:\n      - name: t\n        prompt: hi\n        contains: [hi]\n",
    )
    with pytest.raises(ManifestError, match=r"unknown agent 'sol'.*Did you mean 'solo'") as exc:
        compile_manifest(tmp_path)
    assert exc.value.code == "E_TEST_UNKNOWN_AGENT"


@pytest.mark.parametrize(
    "tests_yaml",
    [
        "comparison:\n  name: cmp\n  prompt: hi\n  agents:\n    - agent: solo\n    - agent: sol\n  says: [best]\n",
        "conversation:\n  name: talk\n  agent: sol\n  turns:\n    - prompt: hi\n      contains: [hi]\n",
    ],
    ids=["comparison-arm", "conversation"],
)
def test_singular_test_for_an_unknown_agent_fails_compile(tmp_path: Path, tests_yaml: str) -> None:
    _project_with_test_suite(tmp_path, tests_yaml=tests_yaml)
    with pytest.raises(ManifestError, match=r"unknown agent 'sol'.*Did you mean 'solo'") as exc:
        compile_manifest(tmp_path)
    assert exc.value.code == "E_TEST_UNKNOWN_AGENT"


def test_schema_file_tests_for_an_unknown_agent_fail_compile(tmp_path: Path) -> None:
    _minimal_project(tmp_path)
    (tmp_path / "agents" / "schema.yaml").write_text(
        "agents:\n  - name: sol\n    tests:\n      - name: t\n        prompt: hi\n        contains: [hi]\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match=r"unknown agent 'sol'.*Did you mean 'solo'") as exc:
        compile_manifest(tmp_path)
    assert exc.value.code == "E_TEST_UNKNOWN_AGENT"


def test_selective_compile_skips_the_test_agent_check(tmp_path: Path) -> None:
    _project_with_test_suite(
        tmp_path,
        tests_yaml="agents:\n  - agent: other\n    tests:\n      - name: t\n        prompt: hi\n        contains: [hi]\n",
    )
    assert "solo" in compile_manifest(tmp_path, compile_selector="solo").agents
