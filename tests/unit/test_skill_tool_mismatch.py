"""Unit tests for compile-time skill tool mismatch warnings."""

from __future__ import annotations

import logging

from abt.artifacts.compile_workflow.phase_finalize import _tool_covered, _warn_skill_tool_mismatches
from abt.artifacts.compile_workflow.types import WirePhaseResult
from abt.artifacts.models import AgentResource, SkillResource


def _make_agent(tools: list[str], skills: list[str] | None = None) -> AgentResource:
    return AgentResource(
        unique_id="agent.p.test-agent",
        name="test-agent",
        description="test",
        source_path="agents/test-agent.md",
        system_prompt="You are test.",
        tools=tools,
        skills=skills or [],
    )


def _make_skill(path: str, allowed_tools: list[str]) -> SkillResource:
    return SkillResource(
        name=path.strip("/").split("/")[-1],
        path=path,
        source="local",
        allowed_tools=allowed_tools,
    )


def _make_wired(agents: dict[str, AgentResource]) -> WirePhaseResult:
    return WirePhaseResult(
        agent_resources=agents,
        prompt_resources={},
        exposure_resources={},
    )


class TestToolCovered:
    def test_exact_match(self):
        assert _tool_covered("databricks-sql__execute_sql", {"databricks-sql__execute_sql"})

    def test_wildcard_covers(self):
        assert _tool_covered("databricks-sql__execute_sql", {"databricks-sql__*"})

    def test_not_covered(self):
        assert not _tool_covered("databricks-sql__execute_sql", {"slack__send_message"})

    def test_wrong_source_wildcard(self):
        assert not _tool_covered("databricks-sql__execute_sql", {"slack__*"})

    def test_wildcard_spec_itself_covered(self):
        assert _tool_covered("databricks-sql__*", {"databricks-sql__*"})

    def test_wildcard_spec_not_covered_by_specific(self):
        # skill needs all tools from source; specific tool in agent is not enough
        assert not _tool_covered("databricks-sql__*", {"databricks-sql__execute_sql"})


class TestWarnSkillToolMismatches:
    def test_no_warning_when_tool_present(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["mcp__databricks-sql__execute_sql"])
        agent = _make_agent(
            tools=["databricks-sql__execute_sql"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_no_warning_with_wildcard(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["mcp__databricks-sql__execute_sql"])
        agent = _make_agent(
            tools=["databricks-sql__*"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_warning_on_missing_tool(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["mcp__databricks-sql__execute_sql"])
        agent = _make_agent(
            tools=["slack__send_message"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert len(caplog.records) == 1
        assert "agent" in caplog.records[0].message
        assert "mcp__databricks-sql__execute_sql" in caplog.records[0].message

    def test_builtin_tools_skipped(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["Bash", "Read", "Write"])
        agent = _make_agent(
            tools=["slack__send_message"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_non_mcp_prefix_skipped(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["SomeTool", "AnotherTool"])
        agent = _make_agent(
            tools=["slack__send_message"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_empty_agent_tools_skipped(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["mcp__databricks-sql__execute_sql"])
        agent = _make_agent(tools=[], skills=["/.agents/skills/my-skill/"])
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_skill_not_in_manifest_skipped(self, caplog):
        skill = _make_skill("/.agents/skills/other-skill", ["mcp__databricks-sql__execute_sql"])
        agent = _make_agent(
            tools=["slack__send_message"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_skill_with_no_allowed_tools_skipped(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", [])
        agent = _make_agent(
            tools=["slack__send_message"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_mcp_prefix_stripped_correctly(self, caplog):
        skill = _make_skill("/.agents/skills/my-skill", ["mcp__my-source__my_tool"])
        agent = _make_agent(
            tools=["my-source__*"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert not caplog.records

    def test_list_allowed_tools_format(self, caplog):
        """allowed_tools parsed from YAML list format still triggers warning."""
        skill = SkillResource(
            name="my-skill",
            path="/.agents/skills/my-skill",
            source="local",
            allowed_tools=["mcp__slack-api__slack_messages_send"],
        )
        agent = _make_agent(
            tools=["databricks-sql__*"],
            skills=["/.agents/skills/my-skill/"],
        )
        wired = _make_wired({"agent": agent})
        with caplog.at_level(logging.WARNING):
            _warn_skill_tool_mismatches(wired, [skill])
        assert len(caplog.records) == 1
        assert "mcp__slack-api__slack_messages_send" in caplog.records[0].message
