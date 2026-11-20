"""Unit tests for grep-friendly DEBUG instrumentation (``abt --debug``)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from abt.context import VarCallable
from abt.core.compose import run_retrievers_parallel
from abt.core.orchestrator import RunResult
from abt.exposures import ExposureResource
from abt.exposures.dispatcher import dispatch_exposure
from abt.profiles import ProfileTarget


def test_run_retrievers_parallel_logs_retriever_without_prompt_transform(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prov = MagicMock()
    prov.retrieve = MagicMock(return_value="retrieved body")
    monkeypatch.setattr(
        "abt.core.compose.resolve_retriever_provider",
        lambda _t, providers_dir=None: prov,
    )
    r = MagicMock()
    r.type = "web_search"
    r.query_template = None
    r.credentials_ns = ""
    r.config = {}
    profile = MagicMock()
    profile.get_credentials = MagicMock(return_value={})

    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        run_retrievers_parallel(
            {"w": r},
            default_query="qq",
            task_stub="",
            var_callable=VarCallable({}),
            profile=profile,
            project_root=Path("/tmp"),
            providers_dir=None,
            dry_run=False,
        )

    joined = caplog.text
    assert "[RETRIEVER] queries" in joined
    assert "[RETRIEVER] result" in joined
    assert "retrieved body" in joined or "retrieved" in joined


def test_dispatch_exposure_logs_begin_and_returned(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "dispatch.py").write_text(
        "\n".join(
            [
                "from abt.exposures.dispatcher import exposure_dispatcher",
                "",
                "@exposure_dispatcher('slack')",
                "def send(*, result, config, credentials):",
                "    return None",
            ]
        ),
        encoding="utf-8",
    )

    exposure = ExposureResource(
        unique_id="exposure.p.e",
        name="e",
        type="slack",
        credentials_ns="slack",
        config={"channel_id": "{{ var('channel_id') }}", "thread_ts": ""},
        source_path="exposures/e.yaml",
    )
    result = RunResult(ok=True, text="hello output")
    profile = ProfileTarget(
        type="openai",
        model_id="gpt-4.1-mini",
        credentials={"slack": {"bot_token": "xoxb-test"}},
    )
    vc = VarCallable({"channel_id": "C09"})

    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        asyncio.run(
            dispatch_exposure(
                exposure,
                result=result,
                profile=profile,
                var_callable=vc,
                providers_dir=providers_dir,
            )
        )

    text = caplog.text
    assert "[EXPOSURE] dispatch_begin" in text
    assert "hello output" in text
    assert "[EXPOSURE] dispatch_returned" in text
