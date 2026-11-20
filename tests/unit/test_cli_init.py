"""Unit tests for ``abt init`` scaffolding command."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from abt.artifacts.compile import compile_manifest
from abt.cli.init import _init_cmd
from abt.commands.init import (
    _GITIGNORE_ENTRIES,
    InitOptions,
    _merge_gitignore,
    _render_profiles_yaml,
    init_project,
    load_profile_template,
)
from abt.commands.init_templates import (
    INIT_TEMPLATE_ADVANCED,
    INIT_TEMPLATE_BASIC,
    INIT_TEMPLATE_INTERMEDIATE,
)


def _default_options(**overrides) -> InitOptions:
    base = InitOptions(
        project_name="my-project",
        profile_key="my-project",
        provider="bedrock",
        with_tests=True,
        force=False,
        template=INIT_TEMPLATE_INTERMEDIATE,
        provider_params={
            "model_id": "eu.anthropic.claude-haiku-4-5-20251001-v1:0",
            "region": "eu-central-1",
            "aws_profile": "mock/developer",
        },
    )
    for k, v in overrides.items():
        object.__setattr__(base, k, v)
    return base


class TestRenderers:
    def test_profiles_yaml_bedrock(self):
        content = _render_profiles_yaml(
            "myprofile",
            "bedrock",
            {"model_id": "us.claude-3-5", "region": "us-east-1", "aws_profile": "myaws"},
        )
        parsed = yaml.safe_load(content)
        out = parsed["myprofile"]["outputs"]["dev"]
        assert "type" not in out  # provider is encoded in the model_id prefix
        assert out["model_id"] == "bedrock_converse:us.claude-3-5"
        assert out["env"]["AWS_PROFILE"] == "myaws"
        assert out["env"]["AWS_REGION"] == "us-east-1"

    def test_profiles_yaml_openai(self):
        content = _render_profiles_yaml(
            "openai-proj",
            "openai",
            {"model_id": "gpt-4.1", "env_var_name": "MY_KEY"},
        )
        parsed = yaml.safe_load(content)
        out = parsed["openai-proj"]["outputs"]["dev"]
        assert "type" not in out  # provider is encoded in the model_id prefix
        assert out["model_id"] == "openai:gpt-4.1"

    @pytest.mark.parametrize(
        ("provider", "default_env"), [("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY")]
    )
    def test_profiles_yaml_references_the_key_by_env_var_name(self, provider, default_env):
        for params, expected in (({"env_var_name": "MY_KEY"}, "MY_KEY"), ({}, default_env)):
            parsed = yaml.safe_load(_render_profiles_yaml("p", provider, params))
            api_key = parsed["p"]["outputs"]["dev"]["credentials"][provider]["api_key"]
            assert api_key == "{{ env_var('" + expected + "') }}"

    @pytest.mark.parametrize("provider", ["anthropic", "openai", "bedrock"])
    def test_profile_template_and_renderer_share_the_default_model(self, provider):
        default = load_profile_template(provider)["prompts"]["model_id"]["default"]
        rendered = yaml.safe_load(_render_profiles_yaml("p", provider, {}))["p"]["outputs"]["dev"]["model_id"]
        assert rendered.endswith(default)

    def test_init_does_not_write_a_key_from_the_environment(self, tmp_path, monkeypatch):
        secret = "sk-" + "x" * 24  # built at run time: a fixture shaped like a key
        monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
        init_project(tmp_path, _default_options(provider="anthropic", provider_params={}))
        assert secret not in (tmp_path / "profiles.yaml").read_text()

    def test_profiles_yaml_anthropic_has_commented_base_url_hint(self):
        content = _render_profiles_yaml("myprofile", "anthropic", {})
        assert "# base_url:" in content
        # Commented out — parses as plain credentials, no base_url key.
        parsed = yaml.safe_load(content)
        out = parsed["myprofile"]["outputs"]["dev"]
        assert "base_url" not in out["credentials"]["anthropic"]

    def test_profiles_yaml_openai_has_commented_base_url_hint(self):
        content = _render_profiles_yaml("myprofile", "openai", {})
        assert "# base_url:" in content
        parsed = yaml.safe_load(content)
        out = parsed["myprofile"]["outputs"]["dev"]
        assert "base_url" not in out["credentials"]["openai"]

    def test_profiles_yaml_unknown_provider_raises(self):
        with pytest.raises(ValueError, match="Unknown provider"):
            _render_profiles_yaml("k", "turbo-provider", {})


class TestMergeGitignore:
    def test_creates_file_if_missing(self, tmp_path):
        gi = tmp_path / ".gitignore"
        changed = _merge_gitignore(gi, ["target/", "logs/"])
        assert changed
        assert "target/" in gi.read_text()
        assert "logs/" in gi.read_text()

    def test_appends_missing_entries(self, tmp_path):
        gi = tmp_path / ".gitignore"
        gi.write_text("*.pyc\n")
        _merge_gitignore(gi, ["target/", "*.pyc"])
        text = gi.read_text()
        assert text.count("*.pyc") == 1
        assert "target/" in text

    def test_no_change_when_all_present(self, tmp_path):
        gi = tmp_path / ".gitignore"
        gi.write_text("\n".join(_GITIGNORE_ENTRIES) + "\n")
        changed = _merge_gitignore(gi, _GITIGNORE_ENTRIES)
        assert not changed


class TestInitProjectNew:
    def test_creates_expected_intermediate_files(self, tmp_path):
        opts = _default_options()
        root = tmp_path / "my-project"
        init_project(root, opts)

        assert (root / "abt.yaml").exists()
        assert (root / "agents/reviewer.md").exists()
        assert (root / "agents/analyst.md").exists()
        assert (root / "transformers/validate_json.yaml").exists()
        assert (root / "tools/word_count.py").exists()
        assert (root / "tests/reviewer.yaml").exists()
        # The docs put the venv inside the project folder, so a fresh project must ignore it.
        assert ".venv/" in (root / ".gitignore").read_text().splitlines()
        # ``abt deps`` installs packages here; a fresh project must not commit them.
        assert ".abt_packages/" in (root / ".gitignore").read_text().splitlines()
        assert (root / "profiles.yaml").exists()
        assert (root / ".gitignore").exists()

    def test_intermediate_abt_yaml_config_and_vars(self, tmp_path):
        opts = _default_options()
        root = tmp_path / "p"
        init_project(root, opts)
        parsed = yaml.safe_load((root / "abt.yaml").read_text())
        assert parsed["config"]["general_purpose_subagent"] is False
        middleware_names = [next(iter(m)) for m in parsed["config"]["middleware"]]
        assert middleware_names == ["tool_retry", "model_call_limit", "token_budget", "run_timeout"]
        assert parsed["vars"]["reviewer_org"] == "your-team-name"

    def test_compile_manifest_intermediate(self, tmp_path):
        opts = _default_options(force=True)
        root = tmp_path / "p"
        init_project(root, opts)
        manifest = compile_manifest(root)
        assert "reviewer" in manifest.agents
        assert "analyst" in manifest.agents

    def test_profiles_yaml_valid_yaml(self, tmp_path):
        opts = _default_options()
        root = tmp_path / "p"
        init_project(root, opts)
        parsed = yaml.safe_load((root / "profiles.yaml").read_text())
        assert "my-project" in parsed

    def test_no_tests_skips_tests_dir(self, tmp_path):
        opts = _default_options(with_tests=False)
        root = tmp_path / "p"
        init_project(root, opts)
        assert not (root / "tests").exists()

    def test_gitignore_contains_profiles_yaml(self, tmp_path):
        opts = _default_options()
        root = tmp_path / "p"
        init_project(root, opts)
        text = (root / ".gitignore").read_text()
        assert "profiles.yaml" in text

    def test_returns_written_paths(self, tmp_path):
        opts = _default_options()
        root = tmp_path / "p"
        created = init_project(root, opts)
        assert len(created) > 0
        assert all(isinstance(p, Path) for p in created)

    def test_basic_scaffold_compiles(self, tmp_path):
        root = tmp_path / "basic_proj"
        opts = _default_options(template=INIT_TEMPLATE_BASIC, force=True)
        init_project(root, opts)
        m = compile_manifest(root)
        assert set(m.agents) == {"analyst", "reviewer"}
        parsed = yaml.safe_load((root / "abt.yaml").read_text())
        assert "vars" not in parsed
        assert "- analyst" in (root / "agents" / "reviewer.md").read_text()

    def test_advanced_scaffold_compiles(self, tmp_path):
        root = tmp_path / "prod"
        opts = _default_options(
            template=INIT_TEMPLATE_ADVANCED,
            profile_key="prodprof",
            project_name="prod",
            force=True,
        )
        init_project(root, opts)
        m = compile_manifest(root)
        assert "supervisor" in m.agents

    def test_intermediate_reviewer_frontmatter_has_no_mode_key(self, tmp_path):
        root = tmp_path / "prod"
        opts = _default_options(
            template=INIT_TEMPLATE_INTERMEDIATE,
            profile_key="prodprof",
            project_name="prod",
            force=True,
        )
        init_project(root, opts)
        frontmatter = yaml.safe_load((root / "agents" / "reviewer.md").read_text().split("---")[1])
        # The agent spec has no `mode` field, so the key would be silently ignored and only mislead readers.
        assert "mode" not in frontmatter

    @pytest.mark.parametrize("template", [INIT_TEMPLATE_BASIC, INIT_TEMPLATE_INTERMEDIATE, INIT_TEMPLATE_ADVANCED])
    def test_scaffold_does_not_set_temperature(self, tmp_path, template):
        root = tmp_path / "proj"
        init_project(root, _default_options(template=template, force=True))
        # Some models (e.g. claude-sonnet-5-5) reject any value but 1, so a starter that sets one breaks first runs.
        offenders = [
            str(p.relative_to(root))
            for p in root.rglob("*")
            if p.is_file() and p.suffix in {".md", ".yaml"} and "temperature:" in p.read_text()
        ]
        assert offenders == []


class TestInitProjectExisting:
    def test_does_not_overwrite_abt_yaml(self, tmp_path):
        root = tmp_path / "p"
        root.mkdir()
        original = "# original\nprofile: original\n"
        (root / "abt.yaml").write_text(original)

        opts = _default_options(force=False)
        init_project(root, opts)

        assert (root / "abt.yaml").read_text() == original

    def test_creates_missing_agents_in_existing_project(self, tmp_path):
        root = tmp_path / "p"
        root.mkdir()
        (root / "abt.yaml").write_text("profile: existing\n")

        opts = _default_options(force=False)
        init_project(root, opts)

        assert (root / "agents/reviewer.md").exists()
        assert (root / "agents/analyst.md").exists()

    def test_force_overwrites_abt_yaml(self, tmp_path):
        root = tmp_path / "p"
        root.mkdir()
        (root / "abt.yaml").write_text("profile: original\n")

        opts = _default_options(force=True, profile_key="new-profile")
        init_project(root, opts)

        parsed = yaml.safe_load((root / "abt.yaml").read_text())
        assert parsed["profile"] == "new-profile"

    def test_gitignore_dedup(self, tmp_path):
        root = tmp_path / "p"
        root.mkdir()
        (root / "abt.yaml").write_text("profile: x\n")
        (root / ".gitignore").write_text("target/\nlogs/\n")

        opts = _default_options()
        init_project(root, opts)

        text = (root / ".gitignore").read_text()
        assert text.count("target/") == 1
        assert text.count("logs/") == 1

    def test_partial_scaffold_preserves_existing_agent_file(self, tmp_path):
        root = tmp_path / "p"
        root.mkdir()
        (root / "agents").mkdir()
        custom = "# custom agent\n"
        (root / "agents" / "custom.md").write_text(custom)

        opts = _default_options(force=False)
        init_project(root, opts)

        assert (root / "abt.yaml").exists()
        assert (root / "agents" / "custom.md").read_text() == custom
        assert (root / "agents" / "reviewer.md").exists()


class TestCliRunner:
    def test_no_input_exits_zero(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["my-proj", "--project-root", str(tmp_path), "--no-input"],
        )
        assert result.exit_code == 0, result.output
        assert (tmp_path / "my-proj" / "abt.yaml").exists()

    def test_no_input_in_place(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["--project-root", str(tmp_path), "--no-input"],
        )
        assert result.exit_code == 0, result.output
        assert (tmp_path / "abt.yaml").exists()

    def test_no_input_openai_provider(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["myproj", "--project-root", str(tmp_path), "--no-input", "--provider", "openai"],
        )
        assert result.exit_code == 0, result.output
        parsed = yaml.safe_load((tmp_path / "myproj" / "profiles.yaml").read_text())
        assert parsed["myproj"]["outputs"]["dev"]["model_id"] == "openai:gpt-4.1-mini"

    def test_existing_project_no_force_no_input_patches_only(self, tmp_path):
        (tmp_path / "abt.yaml").write_text("profile: existing\n")
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["--project-root", str(tmp_path), "--no-input"],
        )
        assert result.exit_code == 0, result.output
        assert (tmp_path / "abt.yaml").read_text() == "profile: existing\n"
        assert (tmp_path / "agents" / "reviewer.md").exists()

    def test_existing_project_with_force_overwrites(self, tmp_path):
        (tmp_path / "abt.yaml").write_text("profile: old\n")
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["--project-root", str(tmp_path), "--no-input", "--force", "--profile", "new"],
        )
        assert result.exit_code == 0, result.output
        parsed = yaml.safe_load((tmp_path / "abt.yaml").read_text())
        assert parsed["profile"] == "new"

    def test_no_tests_flag(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["proj", "--project-root", str(tmp_path), "--no-input", "--no-tests"],
        )
        assert result.exit_code == 0, result.output
        assert not (tmp_path / "proj" / "tests").exists()

    def test_output_contains_next_steps_intermediate(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["proj", "--project-root", str(tmp_path), "--no-input"],
        )
        assert "abt compile" in result.output
        assert "Set your LLM provider key" in result.output
        assert "reviewer" in result.output

    def test_template_advanced_next_steps(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["proj", "--project-root", str(tmp_path), "--no-input", "--template", "advanced"],
        )
        assert result.exit_code == 0, result.output
        assert "supervisor" in result.output
        # The next-steps hint points at `abt graph` to inspect a workflow's topology.
        assert "abt graph incident_response" in result.output

    def test_default_template_is_the_small_starter(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(_init_cmd, ["proj", "--project-root", str(tmp_path), "--no-input"])
        assert result.exit_code == 0, result.output
        root = tmp_path / "proj"
        assert (root / "agents" / "reviewer.md").exists()
        assert not (root / "transformers").exists()
        assert not (root / "contracts").exists()

    def test_template_basic_next_steps(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            _init_cmd,
            ["proj", "--project-root", str(tmp_path), "--no-input", "--template", "basic"],
        )
        assert result.exit_code == 0, result.output
        assert '-p "Review: revenue grew 40%, no citations."' in result.output
        assert "--dry-run" in result.output
        assert (tmp_path / "proj" / "agents" / "reviewer.md").exists()


class TestInitTemplates:
    def _opts(self, template: str, **kwargs) -> InitOptions:
        return _default_options(template=template, force=True, **kwargs)

    def test_intermediate_creates_core_files(self, tmp_path):
        root = tmp_path / "mid"
        init_project(root, self._opts(INIT_TEMPLATE_INTERMEDIATE))
        assert (root / "contracts/review_result.py").exists()
        assert (root / "few_shots/analyst_example.yaml").exists()

    def test_intermediate_compile_manifest(self, tmp_path):
        root = tmp_path / "mid"
        init_project(root, self._opts(INIT_TEMPLATE_INTERMEDIATE))
        manifest = compile_manifest(root)
        assert "reviewer" in manifest.agents

    def test_basic_minimal_layout(self, tmp_path):
        root = tmp_path / "b"
        init_project(root, self._opts(INIT_TEMPLATE_BASIC))
        written = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        assert written == [
            ".gitignore",
            "abt.yaml",
            "agents/analyst.md",
            "agents/reviewer.md",
            "profiles.yaml",
            "prompts/review_task.md",
            "tests/analyst.yaml",
            "tests/reviewer.yaml",
        ]

    def test_advanced_creates_agent_sources_and_exposures(self, tmp_path):
        root = tmp_path / "prod"
        init_project(root, self._opts(INIT_TEMPLATE_ADVANCED))
        supervisor = (root / "agents/supervisor.md").read_text()
        assert "ref:" not in supervisor
        assert "slack_thread" in supervisor
        assert "slack_reply" in supervisor
        assert "web_search" not in supervisor
        assert (root / "sources/slack_thread.yaml").exists()
        assert (root / "sources/linked_jira.yaml").exists()
        assert (root / "exposures/slack_reply.yaml").exists()
        st = (root / "sources/slack_thread.yaml").read_text()
        assert "type: slack_thread" in st
        ex = (root / "exposures/slack_reply.yaml").read_text()
        assert "type: slack" in ex
        parsed = yaml.safe_load((root / "abt.yaml").read_text())
        assert parsed["vars"]["channel_id"] == ""
        assert parsed["vars"].get("issue_key") == ""
        mw = parsed["config"]["middleware"]
        token_budget = next((e["token_budget"] for e in mw if "token_budget" in e), None)
        assert token_budget is not None and token_budget["max_total_tokens"] == 500000
        assert parsed["config"]["recursion_limit"] == 192
        assert "linked_jira" in supervisor
        assert "to_canonical_json" in supervisor
        retriever_raw = (root / "retrievers/jira_tickets.yaml").read_text()
        assert "query:" in retriever_raw
        assert parsed.get("paths", {}).get("sources") == "sources"
        prof = yaml.safe_load((root / "profiles.yaml").read_text())
        creds = prof["my-project"]["outputs"]["dev"]["credentials"]
        assert "slack" in creds and "atlassian" in creds

    def test_unknown_template_raises(self, tmp_path):
        root = tmp_path / "x"
        opts = _default_options(template="nope", force=True)
        with pytest.raises(ValueError, match="Unknown init template"):
            init_project(root, opts)


class TestTemplateDriftRegressions:
    """Guard-rails against drift between generated templates and the runtime schema."""

    def _scaffold(self, tmp_path: Path, template: str) -> Path:
        root = tmp_path / f"{template}_proj"
        opts = _default_options(template=template, force=True)
        init_project(root, opts)
        return root

    @pytest.mark.parametrize(
        "template",
        [INIT_TEMPLATE_BASIC, INIT_TEMPLATE_INTERMEDIATE, INIT_TEMPLATE_ADVANCED],
    )
    def test_scaffold_compiles(self, tmp_path, template):
        root = self._scaffold(tmp_path, template)
        compile_manifest(root)

    def test_intermediate_json_extract_runs_before_pii_redact(self, tmp_path):
        root = self._scaffold(tmp_path, INIT_TEMPLATE_INTERMEDIATE)
        raw = (root / "agents/reviewer.md").read_text()
        idx_json = raw.index("validate_json")
        idx_pii = raw.index("redact_pii")
        assert idx_json < idx_pii, (
            "validate_json (json_extract) must precede redact_pii in the reviewer's transformers: list; "
            "otherwise PII redaction can mutate quoted JSON punctuation and break extraction."
        )

    def test_basic_abt_yaml_omits_handlers_path(self, tmp_path):
        root = self._scaffold(tmp_path, INIT_TEMPLATE_BASIC)
        parsed = yaml.safe_load((root / "abt.yaml").read_text())
        assert "handlers" not in parsed.get("paths", {})
        assert set(parsed["paths"].keys()) == {"agents", "prompts", "tests"}

    def test_intermediate_abt_yaml_documents_middleware_and_vars(self, tmp_path):
        root = self._scaffold(tmp_path, INIT_TEMPLATE_INTERMEDIATE)
        raw = (root / "abt.yaml").read_text()
        assert "general_purpose_subagent: false" in raw
        assert "tool_retry" in raw
        assert "model_call_limit" in raw
        assert "token_budget" in raw
        assert "run_timeout" in raw
        assert "reviewer_org" in raw

    def test_abt_yaml_documents_judge_model_id(self, tmp_path):
        root = self._scaffold(tmp_path, INIT_TEMPLATE_ADVANCED)
        raw = (root / "abt.yaml").read_text()
        assert "# testing:" in raw
        assert "judge_model_id" in raw

    def test_advanced_prerequisites_cites_current_docs_path(self, tmp_path):
        root = self._scaffold(tmp_path, INIT_TEMPLATE_ADVANCED)
        prereq = (root / "context/setup/prerequisites.md").read_text()
        # Workflow topology (researcher -> responder -> investigate_incident -> supervisor) lives
        # under workflows/, not in agent frontmatter — no docs/build/subagents.md citation.
        assert "docs/subagents.md`" not in prereq
        assert "docs/build/subagents.md" not in prereq
        assert "workflows/incident_response.yaml" in prereq
        assert "abt graph incident_response" in prereq


@pytest.mark.parametrize("template", [INIT_TEMPLATE_BASIC, INIT_TEMPLATE_INTERMEDIATE, INIT_TEMPLATE_ADVANCED])
@pytest.mark.parametrize("with_tests", [True, False])
def test_fresh_scaffold_passes_abt_lint(tmp_path: Path, template: str, with_tests: bool) -> None:
    """``abt init`` output must already be in the canonical format ``abt lint`` enforces in CI."""
    from abt.commands.lint import lint_project

    init_project(tmp_path, _default_options(template=template, with_tests=with_tests))

    assert lint_project(tmp_path) == []
