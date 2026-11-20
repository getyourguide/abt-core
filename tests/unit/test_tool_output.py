"""Tests for ``abt.packages.tool_output``."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from abt.packages import tool_output
from abt.packages.tool_output import failed_exit_message, ok_if_silent, resolve_output_limit, truncate_tool_output


@pytest.fixture(autouse=True)
def _fresh_private_temp_dir() -> Iterator[None]:
    """The output dir is pinned per process; each test starts from a clean resolution."""
    tool_output._private_temp_dir.cache_clear()
    yield
    tool_output._private_temp_dir.cache_clear()


def _per_user_dirname() -> str:
    # Mirrors the production fallback: platforms without os.getuid (Windows) use the unsuffixed name.
    getuid = getattr(os, "getuid", None)
    return f"abt_tool_output-{getuid()}" if getuid else "abt_tool_output"


def test_resolve_output_limit_default() -> None:
    limit = resolve_output_limit()
    assert limit == 500_000


def test_truncate_tool_output_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")
    assert out.startswith("0123456789")
    assert "TRUNCATED" in out


def test_truncate_tool_output_saves_full_text_to_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    full_text = "0123456789abcdef"
    out = truncate_tool_output(full_text, env_prefix="ABT_X")

    saved_path = Path(out.split("full output saved to ")[1].split(" -- narrow")[0])
    assert saved_path.is_file()
    assert saved_path.read_text(encoding="utf-8") == full_text


def test_saved_output_is_private_to_the_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    saved = Path(out.split("full output saved to ")[1].split(" -- narrow")[0])
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700


def test_saved_output_does_not_write_through_a_planted_symlink(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    target = tmp_path / "victim.txt"
    digest = hashlib.sha256(b"0123456789abcdef").hexdigest()[:16]
    shared = tmp_path / _per_user_dirname()
    shared.mkdir()
    (shared / f"abt_x_{digest}.txt").symlink_to(target)

    truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    assert not target.exists()


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX ownership check")
def test_saved_output_avoids_a_shared_dir_owned_by_someone_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr("abt.packages.tool_output.os.geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    saved = Path(out.split("full output saved to ")[1].split(" -- narrow")[0])
    assert saved.parent != tmp_path / _per_user_dirname()
    assert saved.read_text(encoding="utf-8") == "0123456789abcdef"


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX ownership check")
@pytest.mark.parametrize("kind", ["symlink", "group_writable"])
def test_saved_output_avoids_an_unsafe_shared_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    shared = tmp_path / _per_user_dirname()
    if kind == "symlink":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        shared.symlink_to(elsewhere)
    else:
        shared.mkdir()
        shared.chmod(0o770)

    out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    saved = Path(out.split("full output saved to ")[1].split(" -- narrow")[0])
    assert saved.parent != shared
    if kind == "symlink":
        assert not list((tmp_path / "elsewhere").iterdir())
    assert saved.read_text(encoding="utf-8") == "0123456789abcdef"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX uid in the directory name")
def test_saved_output_dir_is_per_user_and_stable_beside_another_users_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    other_users = tmp_path / "abt_tool_output"
    other_users.mkdir()
    other_users.chmod(0o777)

    first = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")
    second = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    saved = Path(first.split("full output saved to ")[1].split(" -- narrow")[0])
    assert saved.parent == tmp_path / _per_user_dirname()
    assert second == first
    assert not list(other_users.iterdir())


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX uid in the directory name")
def test_saved_output_dir_name_is_abt_tool_output_dash_uid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")

    out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    saved = Path(out.split("full output saved to ")[1].split(" -- narrow")[0])
    assert saved.parent == tmp_path / f"abt_tool_output-{os.getuid()}"


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX permission check")
def test_refused_per_user_dir_falls_back_to_one_dir_for_the_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
    squatted = tmp_path / _per_user_dirname()
    squatted.mkdir()
    squatted.chmod(0o777)

    first = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")
    second = truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

    saved = Path(first.split("full output saved to ")[1].split(" -- narrow")[0])
    assert saved.parent != squatted
    assert second == first


def test_truncate_tool_output_under_limit_does_not_save(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "1000")
    out = truncate_tool_output("short", env_prefix="ABT_X")
    assert out == "short"
    assert "TRUNCATED" not in out


class TestRepoScopedSave:
    """A truncated repo-scoped output must be recoverable with the agent's own tools.

    The saved-output pointer is only useful if the agent can open it. Repo-scoped agents have
    ``file_read``/``repo_search``, both of which take repo-relative paths and reject absolute
    ones, so a pointer into the system temp dir names a file they provably cannot read — the
    truncation becomes silent data loss. These pin the repo-relative pointer instead.
    """

    def test_marker_names_repo_relative_path_and_recovery_tools(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
        save_dir = tmp_path / "abt_tool_output"

        out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_GIT", save_dir=save_dir, rel_root=tmp_path)

        assert "abt_tool_output/abt_git_" in out
        assert str(tmp_path) not in out, "must not leak an absolute path the agent cannot open"
        assert f"file_read(repo_name='{tmp_path.name}', path='abt_tool_output/" in out
        assert f"repo_search(pattern=..., repo_name='{tmp_path.name}', path='abt_tool_output/" in out

    def test_hint_supplies_every_required_tool_argument(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hint an agent must correct before running is a hint it abandons."""
        monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")

        out = truncate_tool_output(
            "0123456789abcdef", env_prefix="ABT_GIT", save_dir=tmp_path / "abt_tool_output", rel_root=tmp_path
        )

        for call in ("file_read(", "repo_search("):
            suggested = out.split(call)[1].split(")")[0]
            assert "repo_name=" in suggested, f"{call} hint omits repo_name: {suggested}"
            assert "path=" in suggested, f"{call} hint omits path: {suggested}"

    def test_full_text_lands_in_the_repo_save_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")
        save_dir = tmp_path / "abt_tool_output"
        full_text = "0123456789abcdef"

        out = truncate_tool_output(full_text, env_prefix="ABT_GIT", save_dir=save_dir, rel_root=tmp_path)

        rel = out.split("saved in this repo at ")[1].split(" -- ")[0]
        assert (tmp_path / rel).read_text(encoding="utf-8") == full_text

    def test_truncation_is_logged(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        """A silent cap is indistinguishable downstream from a complete answer."""
        monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")

        with caplog.at_level("WARNING"):
            truncate_tool_output("0123456789abcdef", env_prefix="ABT_X")

        assert "truncated" in caplog.text
        assert "10 of 16 bytes" in caplog.text

    def test_no_log_when_under_limit(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "1000")

        with caplog.at_level("WARNING"):
            truncate_tool_output("short", env_prefix="ABT_X")

        assert caplog.text == ""

    def test_byte_limit_still_truncates_and_marks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ABT_TOOL_MAX_OUTPUT_BYTES", raising=False)
        monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10")

        out = truncate_tool_output("0123456789abcdef", env_prefix="ABT_GIT")

        assert out.startswith("0123456789")
        assert "TRUNCATED at 10 bytes" in out


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        ("", "", "[ERROR] Command failed (exit 1) with no output."),
        ("  \n", "\n", "[ERROR] Command failed (exit 1) with no output."),
        ("", "boom\n", "[ERROR] Command failed (exit 1):\nboom"),
        ("only stdout\n", "\n", "[ERROR] Command failed (exit 1):\nonly stdout"),
        ("out", "err", "[ERROR] Command failed (exit 1):\nerr"),
        ("", "[ERROR] already marked", "[ERROR] already marked"),
        (None, None, "[ERROR] Command failed (exit 1) with no output."),
    ],
)
def test_failed_exit_message_is_never_empty_and_always_marked(stdout, stderr, expected) -> None:
    assert failed_exit_message(1, stdout, stderr) == expected


def test_ok_if_silent_states_the_success_only_when_nothing_was_printed() -> None:
    assert ok_if_silent("", "Closed PR #1.") == "[OK] Closed PR #1."
    assert ok_if_silent("  \n", "Closed PR #1.") == "[OK] Closed PR #1."
    assert ok_if_silent("https://example.test/pull/1", "Closed PR #1.") == "https://example.test/pull/1"


def test_default_limit_applies_only_when_the_env_var_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tools read by a model pass a smaller default than the generic 500 KB; an explicit env value still wins."""
    monkeypatch.delenv("ABT_TOOL_MAX_OUTPUT_BYTES", raising=False)
    assert resolve_output_limit(default=1_000) == 1_000
    assert resolve_output_limit() == 500_000
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "200")
    assert resolve_output_limit(default=1_000) == 200


def test_truncate_with_default_limit_cuts_at_that_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ABT_TOOL_MAX_OUTPUT_BYTES", raising=False)
    out = truncate_tool_output("x" * 150, env_prefix="ABT_X", default_limit=100)
    assert out.startswith("x" * 100 + "\n[OUTPUT TRUNCATED at 100 bytes")
