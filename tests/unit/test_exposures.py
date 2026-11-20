from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.context import VarCallable
from abt.core.orchestrator import RunResult
from abt.exceptions import ManifestError
from abt.exposures import ExposureResource, discover_exposures
from abt.exposures.dispatcher import build_ad_hoc_exposure, dispatch_exposure
from abt.profiles import ProfileTarget


def _profile_with_slack() -> ProfileTarget:
    return ProfileTarget(
        type="openai",
        model_id="gpt-4.1-mini",
        credentials={"slack": {"bot_token": "xoxb-test"}},
    )


def test_discover_exposures_reads_yaml(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "x.yaml").write_text(
        "\n".join(
            [
                "name: incident-reply",
                "tags: [slack, incidents]",
                "type: slack",
                "credentials: slack",
                "config:",
                "  channel_id: C123",
                "  thread_ts: \"{{ var('thread_ts', '') }}\"",
            ]
        ),
        encoding="utf-8",
    )
    got = discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)
    assert set(got) == {"incident-reply"}
    ex = got["incident-reply"]
    assert ex.type == "slack"
    assert ex.config["channel_id"] == "C123"
    assert ex.tags == ["slack", "incidents"]


def test_discover_exposures_invalid_mapping_raises(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "bad.yaml").write_text("- x\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="expected mapping"):
        discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)


def test_discover_exposures_missing_name_raises(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "a.yaml").write_text("type: slack\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="missing required 'name'"):
        discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)


def test_discover_exposures_duplicate_name_raises(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    body = "name: dup\ntype: slack\ncredentials: slack\nconfig:\n  channel_id: C\n"
    (tmp_path / "exposures" / "one.yaml").write_text(body, encoding="utf-8")
    (tmp_path / "exposures" / "two.yaml").write_text(body, encoding="utf-8")
    with pytest.raises(ManifestError, match="Duplicate exposure name"):
        discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)


def test_discover_exposures_invalid_config_type_raises(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "a.yaml").write_text(
        "name: e\ntype: slack\ncredentials: slack\nconfig: [1,2]\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="invalid config"):
        discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)


def test_discover_exposures_invalid_freshness_raises(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "a.yaml").write_text(
        "name: e\ntype: slack\ncredentials: slack\nfreshness: not-a-dict\nconfig:\n  channel_id: C\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="invalid freshness"):
        discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)


def test_discover_exposures_missing_type_raises(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "a.yaml").write_text(
        "name: e\ncredentials: slack\nconfig:\n  channel_id: C\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError, match="missing required 'type'"):
        discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)


def test_discover_exposures_minimal_flat_schema(tmp_path: Path) -> None:
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "x.yaml").write_text(
        "name: x\ntype: slack\ncredentials: slack\nconfig:\n  channel_id: C1\n",
        encoding="utf-8",
    )
    got = discover_exposures(tmp_path / "exposures", project_name="p", project_root=tmp_path)
    assert got["x"].type == "slack"
    assert got["x"].config["channel_id"] == "C1"


def test_dispatch_exposure_missing_var_after_compile_uses_io_required_var_names() -> None:
    exposure = ExposureResource(
        unique_id="exposure.p.e",
        name="e",
        type="slack",
        credentials_ns="slack",
        config={"channel_id": "", "thread_ts": ""},
        io_required_var_names=("channel_id",),
        source_path="exposures/e.yaml",
    )
    result = RunResult(ok=True, text="hello")

    import asyncio

    with pytest.raises(ValueError, match="missing required vars"):
        asyncio.run(
            dispatch_exposure(
                exposure,
                result=result,
                profile=_profile_with_slack(),
                var_callable=VarCallable({}),
                providers_dir=None,
            )
        )


def test_dispatch_exposure_uses_project_dispatcher(tmp_path: Path) -> None:
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    out_file = tmp_path / "payload.txt"
    (providers_dir / "dispatch.py").write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "from abt.exposures.dispatcher import exposure_dispatcher",
                "",
                "@exposure_dispatcher('slack')",
                "def send(*, result, config, credentials):",
                f"    Path({str(out_file)!r}).write_text(config['channel_id'] + '|' + config.get('thread_ts','') + '|' + credentials.get('bot_token','') + '|' + result.text, encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )

    exposure = ExposureResource(
        unique_id="exposure.p.e",
        name="e",
        type="slack",
        credentials_ns="slack",
        config={"channel_id": "{{ var('channel_id') }}", "thread_ts": "{{ var('thread_ts', '') }}"},
        source_path="exposures/e.yaml",
    )
    result = RunResult(ok=True, text="hello")
    vc = VarCallable({"channel_id": "C09", "thread_ts": "177.1"})

    import asyncio

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=result,
            profile=_profile_with_slack(),
            var_callable=vc,
            providers_dir=providers_dir,
        )
    )
    assert out_file.read_text(encoding="utf-8") == "C09|177.1|xoxb-test|hello"


def test_build_ad_hoc_exposure_slack_channel_and_thread() -> None:
    ex = build_ad_hoc_exposure("slack:C0MOCK00002:1700000000.000002")
    assert ex.type == "slack"
    assert ex.config["channel_id"] == "C0MOCK00002"
    assert ex.config["thread_ts"] == "1700000000.000002"


def test_build_ad_hoc_exposure_jira_uses_atlassian_credentials_ns() -> None:
    ex = build_ad_hoc_exposure("jira:MOCK-1")
    assert ex.type == "jira"
    assert ex.credentials_ns == "atlassian"
    assert ex.config["issue_key"] == "MOCK-1"


def test_dispatch_exposure_github_ns_falls_back_to_env_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deployments may set only GITHUB_TOKEN (env) and never populate profiles.yaml's
    credentials.github — the gate must not skip in that case, since
    github_pr_comment_dispatcher's own token resolution already falls back to that env var."""
    monkeypatch.setenv("GITHUB_TOKEN", "gho_env_token")
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    out_file = tmp_path / "payload.txt"
    (providers_dir / "dispatch.py").write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "from abt.exposures.dispatcher import exposure_dispatcher",
                "",
                "@exposure_dispatcher('gh_exposure')",
                "def send(*, result, config, credentials):",
                f"    Path({str(out_file)!r}).write_text('dispatched', encoding='utf-8')",
            ]
        ),
        encoding="utf-8",
    )

    exposure = ExposureResource(
        unique_id="exposure.p.e",
        name="github_pr_comment",
        type="gh_exposure",
        credentials_ns="github",
        config={},
        source_path="exposures/e.yaml",
    )
    result = RunResult(ok=True, text="review body")

    import asyncio

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=result,
            profile=ProfileTarget(type="openai", model_id="gpt-4.1-mini"),
            var_callable=VarCallable({}),
            providers_dir=providers_dir,
        )
    )
    assert out_file.read_text(encoding="utf-8") == "dispatched"


def test_discover_entrypoint_dispatchers_load_failure_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    from abt.contracts.registry import discover_entrypoint_plugins
    from abt.exposures.dispatcher import _is_dispatcher_like

    ep = MagicMock()
    ep.name = "bad_dispatcher"
    ep.load.side_effect = RuntimeError("broken")

    with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"abt.exposure_dispatchers": [ep]}):
        with caplog.at_level(logging.WARNING, logger="abt.contracts.registry"):
            out = discover_entrypoint_plugins("abt.exposure_dispatchers", accept=_is_dispatcher_like)
    assert out == {}
    assert "bad_dispatcher" in caplog.text
    assert "broken" in caplog.text


@pytest.mark.parametrize("use_send", [False, True])
def test_sync_dispatcher_runs_off_the_event_loop(use_send: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sync adapters (smtplib, slack_sdk, urlopen) block — they must not run on the loop thread."""
    import asyncio
    import threading

    from abt.exposures import dispatcher as dispatcher_mod

    seen: dict[str, object] = {}

    def sync_dispatch(*, result, config, credentials) -> None:
        seen["thread"] = threading.current_thread()

    target = type("D", (), {"send": staticmethod(sync_dispatch)})() if use_send else sync_dispatch
    monkeypatch.setattr(dispatcher_mod, "resolve_exposure_dispatcher", lambda *a, **k: target)
    exposure = ExposureResource(
        unique_id="exposure.p.e",
        name="e",
        type="custom",
        credentials_ns="custom",
        config={},
        source_path="exposures/e.yaml",
    )

    async def _run() -> threading.Thread:
        await dispatch_exposure(
            exposure,
            result=RunResult(ok=True, text="hi"),
            profile=ProfileTarget(type="openai", model_id="m", credentials={"custom": {"k": "v"}}),
            var_callable=VarCallable({}),
            providers_dir=None,
        )
        return threading.current_thread()

    loop_thread = asyncio.run(_run())
    assert seen["thread"] is not loop_thread


def test_async_dispatcher_is_awaited_on_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import threading

    from abt.exposures import dispatcher as dispatcher_mod

    seen: dict[str, object] = {}

    async def async_dispatch(*, result, config, credentials) -> None:
        seen["thread"] = threading.current_thread()

    monkeypatch.setattr(dispatcher_mod, "resolve_exposure_dispatcher", lambda *a, **k: async_dispatch)
    exposure = ExposureResource(
        unique_id="exposure.p.e",
        name="e",
        type="custom",
        credentials_ns="custom",
        config={},
        source_path="exposures/e.yaml",
    )

    async def _run() -> threading.Thread:
        await dispatch_exposure(
            exposure,
            result=RunResult(ok=True, text="hi"),
            profile=ProfileTarget(type="openai", model_id="m", credentials={"custom": {"k": "v"}}),
            var_callable=VarCallable({}),
            providers_dir=None,
        )
        return threading.current_thread()

    assert seen.get("thread") is None
    assert asyncio.run(_run()) is seen["thread"]
