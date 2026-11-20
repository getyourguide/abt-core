from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from abt.context import VarCallable
from abt.core.orchestrator import RunResult
from abt.exposures import ExposureResource
from abt.exposures.dispatcher import build_ad_hoc_exposure, dispatch_exposure
from abt.profiles import ProfileTarget


def _profile_no_local_creds() -> ProfileTarget:
    """Profile with no 'local' credentials namespace (the expected production case)."""
    return ProfileTarget(type="openai", model_id="gpt-4.1-mini", credentials={})


def _local_exposure(path: str, mode: str = "overwrite", makedirs: bool = True) -> ExposureResource:
    return ExposureResource(
        unique_id="exposure.p.save",
        name="save",
        type="local",
        credentials_ns="local",
        config={"path": path, "mode": mode, "makedirs": makedirs},
        source_path="exposures/save.yaml",
    )


# ---------------------------------------------------------------------------
# Ad-hoc exposure parsing
# ---------------------------------------------------------------------------


def test_build_ad_hoc_exposure_local_sets_path_and_local_ns() -> None:
    ex = build_ad_hoc_exposure("local:/tmp/out.md")
    assert ex.type == "local"
    assert ex.credentials_ns == "local"
    assert ex.config["path"] == "/tmp/out.md"


# ---------------------------------------------------------------------------
# Dispatcher unit tests
# ---------------------------------------------------------------------------


def test_local_dispatcher_writes_file_overwrite(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "out.md"
    local_dispatcher(
        result=RunResult(ok=True, text="hello world"),
        config={"path": str(dest), "mode": "overwrite"},
        credentials={},
    )
    assert dest.read_text(encoding="utf-8") == "hello world"


def test_local_dispatcher_overwrites_existing_file(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "out.md"
    dest.write_text("old content", encoding="utf-8")

    local_dispatcher(
        result=RunResult(ok=True, text="new content"),
        config={"path": str(dest), "mode": "overwrite"},
        credentials={},
    )
    assert dest.read_text(encoding="utf-8") == "new content"


def test_local_dispatcher_appends_with_separator(tmp_path: Path) -> None:
    from abt.adapters.local import _APPEND_SEPARATOR, local_dispatcher

    dest = tmp_path / "out.md"
    dest.write_text("first run", encoding="utf-8")

    local_dispatcher(
        result=RunResult(ok=True, text="second run"),
        config={"path": str(dest), "mode": "append"},
        credentials={},
    )
    content = dest.read_text(encoding="utf-8")
    assert content == "first run" + _APPEND_SEPARATOR + "second run"


def test_local_dispatcher_creates_parent_dirs_when_makedirs_true(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "nested" / "deep" / "out.md"
    local_dispatcher(
        result=RunResult(ok=True, text="content"),
        config={"path": str(dest), "makedirs": True},
        credentials={},
    )
    assert dest.exists()
    assert dest.read_text(encoding="utf-8") == "content"


def test_local_dispatcher_raises_when_makedirs_false_and_dir_missing(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "missing_dir" / "out.md"

    with pytest.raises(FileNotFoundError, match="does not exist"):
        local_dispatcher(
            result=RunResult(ok=True, text="content"),
            config={"path": str(dest), "makedirs": False},
            credentials={},
        )


def test_local_dispatcher_raises_on_empty_path() -> None:
    from abt.adapters.local import local_dispatcher

    with pytest.raises(ValueError, match="config.path"):
        local_dispatcher(
            result=RunResult(ok=True, text="content"),
            config={"path": ""},
            credentials={},
        )


def test_local_dispatcher_raises_on_invalid_mode(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "out.md"
    with pytest.raises(ValueError, match="mode"):
        local_dispatcher(
            result=RunResult(ok=True, text="content"),
            config={"path": str(dest), "mode": "truncate"},
            credentials={},
        )


def test_local_dispatcher_writes_empty_result(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "out.md"
    local_dispatcher(
        result=RunResult(ok=True, text=""),
        config={"path": str(dest)},
        credentials={},
    )
    assert dest.exists()


def test_local_dispatcher_append_creates_file_if_missing(tmp_path: Path) -> None:
    """Append to a non-existing file should create it (no separator prepended)."""
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "new.md"
    local_dispatcher(
        result=RunResult(ok=True, text="first"),
        config={"path": str(dest), "mode": "append"},
        credentials={},
    )
    content = dest.read_text(encoding="utf-8")
    assert content == "first"


def test_local_dispatcher_parses_string_false_for_makedirs(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "missing_dir" / "out.md"

    with pytest.raises(FileNotFoundError, match="does not exist"):
        local_dispatcher(
            result=RunResult(ok=True, text="content"),
            config={"path": str(dest), "makedirs": "false"},
            credentials={},
        )


def test_local_dispatcher_raises_on_invalid_makedirs_value(tmp_path: Path) -> None:
    from abt.adapters.local import local_dispatcher

    dest = tmp_path / "out.md"
    with pytest.raises(ValueError, match="makedirs"):
        local_dispatcher(
            result=RunResult(ok=True, text="content"),
            config={"path": str(dest), "makedirs": "maybe"},
            credentials={},
        )


# ---------------------------------------------------------------------------
# Full workflow tests via dispatch_exposure
# ---------------------------------------------------------------------------


def test_dispatch_exposure_local_skips_credential_check(tmp_path: Path) -> None:
    """Local exposure must succeed even when the profile has no credentials at all."""
    dest = tmp_path / "out.md"
    exposure = _local_exposure(str(dest))
    result = RunResult(ok=True, text="workflow output")

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=result,
            profile=_profile_no_local_creds(),
            var_callable=VarCallable({}),
            providers_dir=None,
        )
    )

    assert dest.read_text(encoding="utf-8") == "workflow output"


def test_dispatch_exposure_local_with_jinja_path(tmp_path: Path) -> None:
    dest_dir = tmp_path / "reports"
    dest_dir.mkdir()

    exposure = ExposureResource(
        unique_id="exposure.p.save",
        name="save",
        type="local",
        credentials_ns="local",
        config={"path": "{{ var('out_dir') }}/report.md", "makedirs": True},
        source_path="exposures/save.yaml",
    )
    result = RunResult(ok=True, text="jinja output")
    vc = VarCallable({"out_dir": str(dest_dir)})

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=result,
            profile=_profile_no_local_creds(),
            var_callable=vc,
            providers_dir=None,
        )
    )

    assert (dest_dir / "report.md").read_text(encoding="utf-8") == "jinja output"
