from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.context import VarCallable
from abt.exceptions import ManifestError
from abt.profiles import ProfileTarget
from abt.sources import (
    SourceResource,
    apply_abt_yaml_source_overrides,
    discover_sources,
    fetch_source_payload,
)


def _profile_with_slack() -> ProfileTarget:
    return ProfileTarget(
        type="openai",
        model_id="gpt-4.1-mini",
        credentials={"slack": {"bot_token": "xoxb-test"}},
    )


def test_discover_sources_reads_yaml(tmp_path: Path) -> None:
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "slack.yaml").write_text(
        "\n".join(
            [
                "name: slack_thread",
                "type: slack_thread",
                "credentials: slack",
                "tags: [slack, e2e]",
                "config:",
                "  channel_id: \"{{ var('channel_id') }}\"",
                "  thread_ts: \"{{ var('thread_ts') }}\"",
            ]
        ),
        encoding="utf-8",
    )
    found = discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)
    assert set(found) == {"slack_thread"}
    assert found["slack_thread"].credentials_ns == "slack"
    assert found["slack_thread"].config["channel_id"] == "{{ var('channel_id') }}"
    assert found["slack_thread"].tags == ["slack", "e2e"]
    assert found["slack_thread"].io_required_var_names == ("channel_id", "thread_ts")


def test_apply_abt_yaml_source_overrides_merges_config(tmp_path: Path) -> None:
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "s.yaml").write_text(
        "\n".join(
            [
                "name: slack_thread",
                "type: slack_thread",
                "credentials: slack",
                "config:",
                "  max_messages: 50",
                "  other: from_yaml",
            ]
        ),
        encoding="utf-8",
    )
    found = discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)
    (tmp_path / "abt.yaml").write_text(
        "\n".join(
            [
                "sources:",
                "  slack_thread:",
                "    config:",
                "      max_messages: 120",
                "      from_abt: true",
            ]
        ),
        encoding="utf-8",
    )
    merged = apply_abt_yaml_source_overrides(found, tmp_path)
    cfg = merged["slack_thread"].config
    assert cfg["max_messages"] == 120
    assert cfg["other"] == "from_yaml"
    assert cfg["from_abt"] is True


def test_apply_abt_yaml_source_overrides_unknown_source_logs(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "s.yaml").write_text(
        "name: only_one\ntype: slack_thread\ncredentials: slack\n",
        encoding="utf-8",
    )
    found = discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)
    (tmp_path / "abt.yaml").write_text(
        "sources:\n  ghost:\n    config:\n      x: 1\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        merged = apply_abt_yaml_source_overrides(found, tmp_path)
    assert "ghost" in caplog.text
    assert merged["only_one"].config == {}


def test_discover_sources_duplicate_name_raises(tmp_path: Path) -> None:
    (tmp_path / "sources" / "a").mkdir(parents=True)
    (tmp_path / "sources" / "b").mkdir(parents=True)
    (tmp_path / "sources" / "a" / "x.yaml").write_text("name: dup\ntype: t\n", encoding="utf-8")
    (tmp_path / "sources" / "b" / "x.yaml").write_text("name: dup\ntype: t2\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="Duplicate source name"):
        discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)


def test_fetch_source_payload_missing_var_errors_by_default() -> None:
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="slack_thread",
        credentials_ns="slack",
        config={
            "channel_id": "{{ var('channel_id') }}",
            "thread_ts": "{{ var('thread_ts') }}",
        },
        source_path="sources/s.yaml",
    )
    with pytest.raises(ValueError, match="missing required vars"):
        fetch_source_payload(
            src,
            var_callable=VarCallable({"channel_id": "C123"}),
            profile=_profile_with_slack(),
        )


def test_fetch_source_payload_missing_var_after_compile_uses_io_required_var_names() -> None:
    """Compiled ``config`` no longer contains ``var()``; metadata must still enforce vars."""
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="slack_thread",
        credentials_ns="slack",
        config={"channel_id": "", "thread_ts": ""},
        io_required_var_names=("channel_id", "thread_ts"),
        source_path="sources/s.yaml",
    )
    with pytest.raises(ValueError, match="missing required vars"):
        fetch_source_payload(
            src,
            var_callable=VarCallable({}),
            profile=_profile_with_slack(),
        )


def test_fetch_source_payload_unresolvable_type_fails_before_credentials_check() -> None:
    """An unknown ``type:`` must surface its own actionable error, not a confusing "no
    usable credentials" message from a namespace that's missing for an unrelated reason
    (the type not existing at all)."""
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="not_a_real_type",
        credentials_ns="not_a_real_type",
        config={},
        source_path="sources/s.yaml",
    )
    with pytest.raises(ValueError, match="No source provider registered for type 'not_a_real_type'"):
        fetch_source_payload(
            src,
            var_callable=VarCallable({}),
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
        )


def test_fetch_source_payload_unresolvable_type_suggests_registered_types() -> None:
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="slack_threadd",
        credentials_ns="slack",
        config={},
        source_path="sources/s.yaml",
    )
    with pytest.raises(ValueError, match=r"Did you mean 'slack_thread'\?.*Registered source types: .*jira_issue"):
        fetch_source_payload(
            src,
            var_callable=VarCallable({}),
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
        )


def test_fetch_source_payload_unresolvable_type_still_respects_skip_freshness() -> None:
    """An unresolvable type is gated through the same freshness action as missing
    credentials, not an unconditional raise — a source explicitly marked
    on_missing_credentials: skip for an environment-specific optional integration must
    keep degrading to "" gracefully, even when that integration's extra isn't installed."""
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="not_a_real_type",
        credentials_ns="not_a_real_type",
        config={},
        freshness={"on_missing_credentials": "skip"},
        source_path="sources/s.yaml",
    )
    got = fetch_source_payload(
        src,
        var_callable=VarCallable({}),
        profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
    )
    assert got == ""


def test_discover_sources_reads_requires_credentials_flag(tmp_path: Path) -> None:
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "s.yaml").write_text(
        "name: standup_notes\ntype: static_text\nrequires_credentials: false\nconfig:\n  text: hi\n",
        encoding="utf-8",
    )
    found = discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)
    assert found["standup_notes"].requires_credentials is False


def test_discover_sources_requires_credentials_defaults_true(tmp_path: Path) -> None:
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "s.yaml").write_text("name: n\ntype: slack_thread\n", encoding="utf-8")
    found = discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)
    assert found["n"].requires_credentials is True


def test_discover_sources_requires_credentials_rejects_non_bool(tmp_path: Path) -> None:
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "s.yaml").write_text(
        'name: n\ntype: static_text\nrequires_credentials: "false"\n',
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="invalid requires_credentials"):
        discover_sources(tmp_path / "sources", project_name="p", project_root=tmp_path)


def test_fetch_source_payload_requires_credentials_false_skips_gate(tmp_path: Path) -> None:
    """A provider needing no credentials must not be silently gated to '' just
    because profiles.yaml has no block under its own type namespace — no profile has one,
    by definition, for a provider that genuinely needs none."""
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "static_text.py").write_text(
        "\n".join(
            [
                "from abt.sources.registry import source_provider",
                "",
                "@source_provider('static_text')",
                "def provide(*, credentials, config):",
                "    return str(config.get('text', ''))",
            ]
        ),
        encoding="utf-8",
    )
    src = SourceResource(
        unique_id="source.p.s",
        name="standup_notes",
        type="static_text",
        credentials_ns="static_text",
        config={"text": "hello"},
        requires_credentials=False,
        source_path="sources/s.yaml",
    )
    with patch("abt.sources.get_project_config", return_value=MagicMock(source_fetch_timeout_seconds=60.0)):
        got = fetch_source_payload(
            src,
            var_callable=VarCallable({}),
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
            providers_dir=providers_dir,
        )
    assert got == "hello"


def test_fetch_source_payload_provider_gets_rendered_config_only(tmp_path: Path) -> None:
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "cfg_only.py").write_text(
        "\n".join(
            [
                "from abt.sources.registry import source_provider",
                "",
                "@source_provider('cfg_only_src')",
                "def provide(*, credentials, config):",
                "    return f\"{config.get('x', '')}|{config.get('k', '')}\"",
            ]
        ),
        encoding="utf-8",
    )
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="cfg_only_src",
        credentials_ns="slack",
        config={"k": "K", "x": "{{ var('x') }}"},
        source_path="sources/s.yaml",
    )
    with patch("abt.sources.get_project_config", return_value=MagicMock(source_fetch_timeout_seconds=60.0)):
        got = fetch_source_payload(
            src,
            var_callable=VarCallable({"x": "XVAL"}),
            profile=_profile_with_slack(),
            providers_dir=providers_dir,
        )
    assert got == "XVAL|K"


def test_fetch_source_payload_missing_var_can_skip(tmp_path: Path) -> None:
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="slack_thread",
        credentials_ns="slack",
        config={
            "channel_id": "{{ var('channel_id') }}",
            "thread_ts": "{{ var('thread_ts') }}",
        },
        freshness={"on_missing_vars": "skip", "on_missing_credentials": "error"},
        source_path="sources/s.yaml",
    )
    assert (
        fetch_source_payload(
            src,
            var_callable=VarCallable({"channel_id": "C123"}),
            profile=_profile_with_slack(),
        )
        == ""
    )


def test_fetch_source_payload_uses_project_provider(tmp_path: Path) -> None:
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "slack_provider.py").write_text(
        "\n".join(
            [
                "from abt.sources.registry import source_provider",
                "",
                "@source_provider('slack_thread')",
                "def provide(*, credentials, config):",
                "    return f\"{config['channel_id']}::{config['thread_ts']}::{credentials.get('bot_token','')}\"",
            ]
        ),
        encoding="utf-8",
    )
    src = SourceResource(
        unique_id="source.p.s",
        name="s",
        type="slack_thread",
        credentials_ns="slack",
        config={
            "channel_id": "{{ var('channel_id') }}",
            "thread_ts": "{{ var('thread_ts') }}",
        },
        source_path="sources/s.yaml",
    )
    with patch("abt.sources.get_project_config", return_value=MagicMock(source_fetch_timeout_seconds=60.0)):
        got = fetch_source_payload(
            src,
            var_callable=VarCallable({"channel_id": "C1", "thread_ts": "177.1"}),
            profile=_profile_with_slack(),
            providers_dir=providers_dir,
        )
    assert got.startswith("C1::177.1::xoxb-test")


def test_fetch_source_payload_github_ns_falls_back_to_env_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deployments may set only GITHUB_TOKEN (env, e.g. mock-service.yml's envFrom secretRef) and
    never populate profiles.yaml's credentials.github — the gate must not error in that case,
    since github_pr_provider's own token resolution already falls back to that env var."""
    monkeypatch.setenv("GITHUB_TOKEN", "gho_env_token")
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "gh_src.py").write_text(
        "\n".join(
            [
                "from abt.sources.registry import source_provider",
                "",
                "@source_provider('gh_src')",
                "def provide(*, credentials, config):",
                "    return 'ok'",
            ]
        ),
        encoding="utf-8",
    )
    src = SourceResource(
        unique_id="source.p.s",
        name="github_pr",
        type="gh_src",
        credentials_ns="github",
        config={},
        source_path="sources/s.yaml",
    )
    with patch("abt.sources.get_project_config", return_value=MagicMock(source_fetch_timeout_seconds=60.0)):
        got = fetch_source_payload(
            src,
            var_callable=VarCallable({}),
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
            providers_dir=providers_dir,
        )
    assert got == "ok"


def test_discover_entrypoint_providers_load_failure_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    from abt.contracts.registry import discover_entrypoint_plugins
    from abt.sources.registry import _is_source_like

    ep = MagicMock()
    ep.name = "broken_ep"
    ep.load.side_effect = ImportError("missing extra")

    with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"abt.source_providers": [ep]}):
        with caplog.at_level(logging.WARNING, logger="abt.contracts.registry"):
            out = discover_entrypoint_plugins("abt.source_providers", accept=_is_source_like)
    assert out == {}
    assert "broken_ep" in caplog.text
    assert "missing extra" in caplog.text


def test_timed_out_fetches_share_a_bounded_thread_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hung provider can't be killed; repeated timeouts must not spawn a new thread each time."""
    import threading

    import abt.sources as sources_mod

    monkeypatch.setattr(sources_mod, "_FETCH_WORKERS", 2)
    monkeypatch.setattr(sources_mod, "_fetch_executor", None)
    release = threading.Event()
    before = set(threading.enumerate())

    def hung(*, credentials, config) -> str:
        release.wait(5)
        return "late"

    try:
        with patch("abt.sources.get_project_config", return_value=MagicMock(source_fetch_timeout_seconds=0.0)):
            for _ in range(4):
                with pytest.raises(TimeoutError):
                    sources_mod._call_source_provider_fetch(hung, credentials={}, config={})
        workers = [t for t in set(threading.enumerate()) - before if t.name.startswith("abt-source-fetch")]
        assert len(workers) <= 2
    finally:
        release.set()
        sources_mod._source_fetch_executor().shutdown(wait=True)


def test_fetch_pool_is_created_once_under_concurrent_first_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """Workflow frontiers fetch sources from several worker threads at once: the lazily built
    pool must still be a single, bounded pool (a race would leak extra unbounded pools)."""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    import abt.sources as sources_mod

    created: list[ThreadPoolExecutor] = []

    class _SlowPool(ThreadPoolExecutor):
        def __init__(self, *args: object, **kwargs: object) -> None:
            time.sleep(0.05)  # widen the check-then-set window
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            created.append(self)

    monkeypatch.setattr(sources_mod, "_fetch_executor", None)
    monkeypatch.setattr(sources_mod, "ThreadPoolExecutor", _SlowPool)
    start = threading.Barrier(8)
    seen: list[ThreadPoolExecutor] = []

    def _first_use() -> None:
        start.wait()
        seen.append(sources_mod._source_fetch_executor())

    threads = [threading.Thread(target=_first_use) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert len(created) == 1
        assert {id(p) for p in seen} == {id(created[0])}
    finally:
        for pool in created:
            pool.shutdown(wait=False)
