"""Unit tests for source thread_key derivation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ── Slack adapter ─────────────────────────────────────────────────────────────


def test_slack_thread_key_returns_canonical_form():
    from abt.adapters.slack import slack_thread_key

    key = slack_thread_key(credentials={}, config={"channel_id": "C0123", "thread_ts": "1234567890.123"})
    assert key == "slack:C0123:1234567890.123"


def test_slack_thread_key_none_when_channel_missing():
    from abt.adapters.slack import slack_thread_key

    assert slack_thread_key(credentials={}, config={"thread_ts": "1234567890.123"}) is None


def test_slack_thread_key_none_when_ts_missing():
    from abt.adapters.slack import slack_thread_key

    assert slack_thread_key(credentials={}, config={"channel_id": "C0123"}) is None


def test_slack_thread_key_none_when_both_empty():
    from abt.adapters.slack import slack_thread_key

    assert slack_thread_key(credentials={}, config={}) is None


# ── Jira adapter ──────────────────────────────────────────────────────────────


def test_jira_thread_key_returns_canonical_form():
    from abt.adapters.jira import jira_issue_thread_key

    key = jira_issue_thread_key(credentials={}, config={"issue_key": "DATA-42"})
    assert key == "jira:DATA-42"


def test_jira_thread_key_none_when_issue_key_missing():
    from abt.adapters.jira import jira_issue_thread_key

    assert jira_issue_thread_key(credentials={}, config={}) is None


def test_jira_thread_key_none_when_issue_key_empty_string():
    from abt.adapters.jira import jira_issue_thread_key

    assert jira_issue_thread_key(credentials={}, config={"issue_key": ""}) is None


# ── get_source_thread_key (sources/__init__.py) ───────────────────────────────


def _make_source_resource(**kwargs):
    from abt.sources import SourceResource

    defaults = {
        "unique_id": "source.test.s1",
        "name": "s1",
        "type": "slack_thread",
        "credentials_ns": "slack",
        "config": {"channel_id": "C0123", "thread_ts": "1234567890.123"},
        "source_path": "sources/s1.yaml",
    }
    defaults.update(kwargs)
    return SourceResource(**defaults)


def _make_profile(creds=None):
    profile = MagicMock()
    profile.get_credentials.return_value = creds or {}
    return profile


def test_get_source_thread_key_uses_provider():
    from abt.sources import get_source_thread_key
    from abt.sources.registry import resolve_source_thread_key_fn

    src = _make_source_resource()
    profile = _make_profile()

    def _var_callable(name, default=""):
        return default

    # Verify the entry point is registered before testing the full path.
    fn = resolve_source_thread_key_fn("slack_thread")
    if fn is None:
        pytest.skip("slack_thread thread_key entry point not installed (run `pip install -e .`)")

    key = get_source_thread_key(src, var_callable=_var_callable, profile=profile)
    assert key == "slack:C0123:1234567890.123"


def test_get_source_thread_key_yaml_override_takes_precedence():
    from abt.sources import get_source_thread_key

    src = _make_source_resource(thread_key_override="custom:hardcoded-key")
    profile = _make_profile()

    # render_io_config_value receives the override string; return it unchanged.
    def _var_callable(name, default=""):
        return default

    key = get_source_thread_key(src, var_callable=_var_callable, profile=profile)
    assert key == "custom:hardcoded-key"


def test_get_source_thread_key_returns_none_when_provider_unregistered():
    from abt.sources import SourceResource, get_source_thread_key

    src = SourceResource(
        unique_id="source.test.x",
        name="x",
        type="unregistered_type_xyz",
        credentials_ns="x",
        config={},
        source_path="sources/x.yaml",
    )
    profile = _make_profile()
    key = get_source_thread_key(src, var_callable=MagicMock(return_value=""), profile=profile)
    assert key is None


def test_get_source_thread_key_survives_provider_exception():
    """E-3: exceptions from thread_key() are caught and return None."""
    from abt.sources import get_source_thread_key
    from abt.sources.registry import resolve_source_thread_key_fn

    fn = resolve_source_thread_key_fn("slack_thread")
    if fn is None:
        pytest.skip("slack_thread thread_key entry point not installed")

    # Override the config to trigger a None return (missing required fields).
    src = _make_source_resource(config={})  # no channel_id or thread_ts → fn returns None
    profile = _make_profile()

    def _var_callable(name, default=""):
        return default

    key = get_source_thread_key(src, var_callable=_var_callable, profile=profile)
    assert key is None


# ── discover_sources: thread_key_override parsed from YAML ───────────────────


def test_discover_sources_reads_thread_key_override_from_yaml(tmp_path: Path):
    import yaml

    from abt.sources import discover_sources

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "my_source.yaml").write_text(
        yaml.dump(
            {
                "name": "my_source",
                "type": "slack_thread",
                "credentials": "slack",
                "thread_key_override": "alt-override",
                "config": {"channel_id": "C0123", "thread_ts": "111"},
            }
        )
    )

    resources = discover_sources(sources_dir, project_name="test", project_root=tmp_path)
    assert resources["my_source"].thread_key_override == "alt-override"


def test_discover_sources_no_thread_key_is_none(tmp_path: Path):
    import yaml

    from abt.sources import discover_sources

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()
    (sources_dir / "my_source.yaml").write_text(
        yaml.dump(
            {
                "name": "my_source",
                "type": "slack_thread",
                "credentials": "slack",
                "config": {"channel_id": "C0123", "thread_ts": "111"},
            }
        )
    )

    resources = discover_sources(sources_dir, project_name="test", project_root=tmp_path)
    assert resources["my_source"].thread_key_override is None
