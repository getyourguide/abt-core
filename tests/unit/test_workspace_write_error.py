"""An unwritable ``target/`` is a typed error naming the directory, not a raw traceback."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest

from abt.infra.io.workspace import workspace_write_error


@pytest.fixture(autouse=True)
def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    return tmp_path


def _denied(path: Path, code: int = errno.EACCES) -> PermissionError:
    return PermissionError(code, os.strerror(code), str(path))


def test_a_denied_write_under_target_is_named_with_the_way_out(_workspace: Path) -> None:
    err = workspace_write_error(_denied(_workspace / "target" / ".context.tmp"))

    assert err is not None
    assert err.code == "E_WORKSPACE_NOT_WRITABLE"
    assert err.exit_code == 1
    assert str(_workspace / "target") in str(err)
    assert err.hint is not None and "AGENT_WORKSPACE_DIR" in err.hint


@pytest.mark.parametrize("name", ["target", "logs"])
def test_a_directory_that_cannot_be_created_is_named_itself(_workspace: Path, name: str) -> None:
    err = workspace_write_error(_denied(_workspace / name))

    assert err is not None
    assert f"Cannot write to {_workspace / name}:" in str(err)


def test_a_nested_path_that_does_not_exist_names_the_nearest_directory_that_does(_workspace: Path) -> None:
    (_workspace / "logs").mkdir()

    err = workspace_write_error(_denied(_workspace / "logs" / "run1" / "x.log"))

    assert err is not None
    assert f"Cannot write to {_workspace / 'logs'}:" in str(err)


def test_an_unstatable_directory_on_the_way_up_is_skipped_not_raised(
    _workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (_workspace / "logs").mkdir()
    blocked = _workspace / "logs" / "run1"
    real_exists = Path.exists

    def exists(self: Path, *args: object, **kwargs: object) -> bool:
        if self == blocked:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(self))
        return real_exists(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "exists", exists)

    err = workspace_write_error(_denied(blocked / "x.log"))

    assert err is not None
    assert f"Cannot write to {_workspace / 'logs'}:" in str(err)


def test_a_bytes_filename_is_understood(_workspace: Path) -> None:
    denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES), os.fsencode(_workspace / "target" / "x"))

    assert workspace_write_error(denied) is not None


def test_a_read_only_filesystem_counts(_workspace: Path) -> None:
    assert workspace_write_error(_denied(_workspace / "logs" / "abt.log", errno.EROFS)) is not None


def test_other_paths_and_other_errors_are_left_alone(_workspace: Path) -> None:
    assert workspace_write_error(_denied(_workspace / "agents" / "x.md")) is None
    assert (
        workspace_write_error(OSError(errno.ENOSPC, "No space left on device", str(_workspace / "target" / "x")))
        is None
    )
    assert workspace_write_error(PermissionError(errno.EACCES, "denied")) is None


def test_the_workspace_override_is_the_directory_that_matters(
    _workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = _workspace / "elsewhere"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(elsewhere))

    assert workspace_write_error(_denied(_workspace / "target" / "x")) is None
    assert workspace_write_error(_denied(elsewhere / "target" / "x")) is not None


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a non-root POSIX user"
)
def test_compile_into_a_read_only_target_prints_the_typed_error(
    _workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from abt.cli import main

    (_workspace / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    (_workspace / "agents").mkdir()
    (_workspace / "agents" / "a.md").write_text("---\ndescription: d\n---\nBody.", encoding="utf-8")
    target = _workspace / "target"
    target.mkdir()
    target.chmod(0o555)
    monkeypatch.setattr(sys, "argv", ["abt", "compile", "--project-root", str(_workspace)])
    try:
        with pytest.raises(SystemExit) as exit_info:
            main()
    finally:
        target.chmod(0o755)

    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "E_WORKSPACE_NOT_WRITABLE" in err and "AGENT_WORKSPACE_DIR" in err
    assert "Traceback" not in err
