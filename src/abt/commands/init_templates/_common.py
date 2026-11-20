"""Shared helpers/constants/types for ``abt init`` scaffolds (template presets)."""

from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path

import yaml

INIT_TEMPLATE_BASIC = "basic"
INIT_TEMPLATE_INTERMEDIATE = "intermediate"
INIT_TEMPLATE_ADVANCED = "advanced"

WriteFn = Callable[[str | Path, str], None]
TouchFn = Callable[[str | Path], None]


def _indent_comment_block(block: str) -> str:
    """Indent a ``# ...`` comment block by two spaces so it nests under ``config:``."""
    if not block:
        return ""
    return "".join(f"  {line}" if line.strip() else line for line in block.splitlines(keepends=True))


def _render_abt_yaml_basic(profile_key: str) -> str:
    return textwrap.dedent(f"""\
        profile: {profile_key}

        paths:
          agents: agents
          prompts: prompts
          tests: tests
    """)


def _render_abt_yaml_intermediate(profile_key: str, *, with_hooks: bool = True) -> str:
    handlers_path_line = "  handlers: handlers\n" if with_hooks else ""
    paths_block = textwrap.dedent(f"""\
        profile: {profile_key}

        paths:
          agents: agents
          prompts: prompts
          few_shots: few_shots
          tools: tools
          macros: macros
          contracts: contracts
          context: context
          tests: tests
          sources: sources
          exposures: exposures
        """)
    config_block = textwrap.dedent("""\

        config:
          general_purpose_subagent: false
          recursion_limit: 2500
          default_subagent_recursion_limit: 2500
          middleware:
            - tool_retry:
                max_retries: 2
                backoff_factor: 2.0
            - model_call_limit:
                max_model_calls: 300
            - token_budget:
                max_total_tokens: 2500000
            - run_timeout:
                graceful_timeout_seconds: 600
                hard_timeout_seconds: 680

        vars:
          reviewer_org: your-team-name
        """)
    return paths_block + handlers_path_line + config_block


def _render_abt_yaml_advanced(profile_key: str) -> str:
    head = textwrap.dedent(f"""\
        profile: {profile_key}

        paths:
          agents: agents
          prompts: prompts
          few_shots: few_shots
          tools: tools
          macros: macros
          contracts: contracts
          context: context
          tests: tests
          sources: sources
          exposures: exposures
          workflows: workflows

        config:
          recursion_limit: 192
          default_subagent_recursion_limit: 128
          middleware:
            - run_timeout:
                graceful_timeout_seconds: 2700
            - model_call_limit:
                max_model_calls: 100
            - token_budget:
                max_total_tokens: 500000
        """)
    testing_block = _indent_comment_block(
        textwrap.dedent("""\
            # Optional: pin a dedicated judge for `says:` checks (abt test, abt bench).
            # testing:
            #   judge_model_id: gpt-4.1-mini
            """)
    )
    tail = textwrap.dedent("""\

        vars:
          channel_id: ""
          thread_ts: ""
          issue_key: ""
          jira_projects: ""
          confluence_spaces: ""
    """)
    return head + testing_block + tail


def _merge_profile_credentials(base_yaml: str, profile_key: str) -> str:
    data = yaml.safe_load(base_yaml) or {}
    block = data.get(profile_key) or {}
    outputs = block.get("outputs") or {}
    dev = outputs.get("dev") or {}
    if not isinstance(dev, dict):
        return base_yaml
    creds = dict(dev.get("credentials") or {})
    creds.setdefault(
        "slack",
        {"bot_token": "{{ env_var('SLACK_BOT_TOKEN') }}"},
    )
    creds.setdefault(
        "atlassian",
        {
            "url": "https://your-org.atlassian.net",
            "username": "your@email.com",
            "api_token": "{{ env_var('ATLASSIAN_API_TOKEN') }}",
        },
    )
    dev["credentials"] = creds
    outputs["dev"] = dev
    block["outputs"] = outputs
    data[profile_key] = block
    return yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)


__all__ = [
    "INIT_TEMPLATE_ADVANCED",
    "INIT_TEMPLATE_BASIC",
    "INIT_TEMPLATE_INTERMEDIATE",
    "TouchFn",
    "WriteFn",
    "_merge_profile_credentials",
    "_render_abt_yaml_advanced",
    "_render_abt_yaml_basic",
    "_render_abt_yaml_intermediate",
]
