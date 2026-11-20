"""Every project under ``examples/`` compiles, lists its agents and loads its test suites without a model call."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from abt import AgentBuildTool
from abt.artifacts import compile_manifest
from abt.project import ProjectContext
from abt.testing.loader import load_test_suites

_EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"
_EXAMPLES = sorted(p.name for p in _EXAMPLES_DIR.iterdir() if (p / "abt.yaml").is_file())


@pytest.fixture
def example_root(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway copy of the example with its profile template activated.

    Copying keeps compile artifacts out of the source tree; the template only references environment
    variables, so dummy values are enough for everything that stops short of a model call.
    """
    for name in ("ANTHROPIC_API_KEY", "SLACK_BOT_TOKEN", "ATLASSIAN_USERNAME", "ATLASSIAN_API_TOKEN"):
        monkeypatch.setenv(name, "placeholder")
    root = tmp_path / request.param
    shutil.copytree(
        _EXAMPLES_DIR / request.param,
        root,
        ignore=shutil.ignore_patterns("target", "logs", "__pycache__", "profiles.yaml"),
    )
    shutil.copy(root / "profiles.yaml.example", root / "profiles.yaml")
    return root


def test_examples_are_discovered() -> None:
    assert {"hello-world", "slack-workflow", "jira-workflow", "test-judges"} <= set(_EXAMPLES)


@pytest.mark.parametrize("example_root", _EXAMPLES, indirect=True)
def test_example_ships_a_profile_template_and_a_readme(example_root: Path) -> None:
    assert (example_root / "profiles.yaml.example").is_file()
    assert (example_root / "README.md").is_file()


@pytest.mark.parametrize("example_root", _EXAMPLES, indirect=True)
def test_example_compiles_and_builds_its_agents(example_root: Path) -> None:
    manifest = compile_manifest(example_root)
    assert manifest.agents
    factory = AgentBuildTool(project_root=example_root, manifest=manifest)
    assert factory.context.project_root == example_root.resolve()


@pytest.mark.parametrize(
    ("example_root", "workflow", "source", "exposure", "trigger"),
    [
        ("slack-workflow", "summarize_thread", "slack_thread", "slack_reply", "slack_mention"),
        ("jira-workflow", "triage_issue", "jira_issue", "jira_triage", "jira_new_issue"),
    ],
    indirect=["example_root"],
)
def test_workflow_examples_wire_a_source_an_exposure_and_a_dormant_trigger(
    example_root: Path, workflow: str, source: str, exposure: str, trigger: str
) -> None:
    manifest = compile_manifest(example_root)
    assert workflow in manifest.workflows
    assert source in manifest.sources
    assert exposure in manifest.exposures
    assert manifest.workflows[workflow].trigger.ref == trigger
    # An example must never start polling someone's Slack or Jira on `abt watch run --all`.
    assert manifest.triggers[trigger].enabled is False


@pytest.mark.parametrize("example_root", ["hello-world", "test-judges"], indirect=True)
def test_example_test_suites_load(example_root: Path) -> None:
    suites = load_test_suites(ProjectContext.from_root(example_root).tests_dir)
    assert suites
    assert all(case.name for suite in suites for case in suite.tests)
