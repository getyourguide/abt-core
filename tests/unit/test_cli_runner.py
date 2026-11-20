"""Tests for ``abt.packages.cli_runner``."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from abt.packages.cli_runner import ensure_binary, run_argv


def test_ensure_binary_resolves_explicit_path(tmp_path: Path) -> None:
    script = tmp_path / "mygit"
    script.write_text("#!/bin/sh\necho ok\n")
    script.chmod(0o755)
    assert ensure_binary("git", path_override=str(script)) is None


def test_ensure_binary_missing_explicit_path(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    err = ensure_binary("git", path_override=str(missing))
    assert err and "command not found" in err


def test_ensure_binary_falls_back_to_which() -> None:
    assert ensure_binary("python", path_override=sys.executable) is None


# --- failed exits are never empty or unmarked (real subprocesses, no mocks) ------------------------
#
# Callers turn an empty result into a success message, and a model reads unmarked text as an answer.


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("import sys; sys.exit(2)", "[ERROR] Command failed (exit 2) with no output."),
        ("import sys; sys.stderr.write('boom\\n'); sys.exit(1)", "[ERROR] Command failed (exit 1):\nboom"),
        (
            "import sys; print('only stdout'); sys.stderr.write('\\n'); sys.exit(3)",
            "[ERROR] Command failed (exit 3):\nonly stdout",
        ),
        ("print('fine')", "fine"),
        ("pass", ""),
    ],
    ids=["silent-failure", "stderr", "blank-stderr-keeps-stdout", "success", "silent-success"],
)
def test_run_argv_marks_failed_exits(code: str, expected: str) -> None:
    assert run_argv(_py(code), timeout=30) == expected


# --- output is bounded while it is read, and the child has no stdin or secrets -----------------------------


def test_run_argv_does_not_hand_its_stdin_to_the_child(feed_stdin) -> None:
    feed_stdin(b"operator input")

    out = run_argv(_py("import sys; print(repr(sys.stdin.read()))"), timeout=30)

    assert out == "''"


def test_run_argv_stops_a_flood_of_output_instead_of_buffering_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from abt.packages import cli_runner, tool_output

    monkeypatch.setattr(cli_runner, "MAX_CAPTURE_BYTES", 100_000)
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "100000")
    monkeypatch.setattr(tool_output, "_save_full_output", lambda text, **_: tmp_path / "saved.txt")
    # Past the cap the child is still running (it sleeps): waiting for it to finish would end in a timeout.
    flood = _py("import sys, time; sys.stdout.write('x' * 5_000_000); sys.stdout.flush(); time.sleep(60)")

    started = time.monotonic()
    out = run_argv(flood, timeout=30, env_prefix="ABT_TEST")

    assert time.monotonic() - started < 20
    assert out.startswith("x" * 100) and "[OUTPUT TRUNCATED" in out and "[TIMEOUT]" not in out


def test_run_capped_reports_the_cut_and_keeps_the_stream_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import cli_runner

    monkeypatch.setattr(cli_runner, "MAX_CAPTURE_BYTES", 10_000)
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "10000")
    flood = _py("import sys, time; sys.stdout.write('x' * 1_000_000); sys.stdout.flush(); time.sleep(60)")

    result = cli_runner.run_capped(flood, timeout=30, env=dict(os.environ))

    assert result.truncated is True
    assert result.returncode != 0  # the kill is reported as it is; read-style callers go by `truncated`
    assert 10_000 <= len(result.stdout) < 10_500
    assert "[OUTPUT CAPPED at 10000 bytes" in result.stdout


def test_run_capped_flags_nothing_for_a_stderr_flood_and_keeps_the_real_status() -> None:
    from abt.packages.cli_runner import run_capped

    result = run_capped(
        _py("import sys; sys.stderr.write('e' * 200_000 + 'END'); sys.exit(2)"), timeout=30, env=dict(os.environ)
    )

    assert (result.returncode, result.truncated) == (2, False)
    assert len(result.stderr) <= 16 * 1024 and result.stderr.endswith("END")


def test_run_capped_keeps_the_real_exit_status_of_a_command_that_finished() -> None:
    from abt.packages.cli_runner import run_capped

    result = run_capped(
        _py("import sys; print('out'); sys.stderr.write('bad'); sys.exit(3)"), timeout=30, env=dict(os.environ)
    )

    assert (result.returncode, result.stdout.strip(), result.stderr, result.truncated) == (3, "out", "bad", False)


def test_run_argv_child_gets_only_allow_listed_host_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sentinel")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sentinel")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    code = "import os; print(' '.join(sorted(k for k in os.environ if k in ('ANTHROPIC_API_KEY','AWS_SECRET_ACCESS_KEY','HTTPS_PROXY','DD_API_KEY'))))"

    out = run_argv(_py(code), timeout=30, env={"DD_API_KEY": "explicit"})

    assert out == "DD_API_KEY HTTPS_PROXY"


def test_a_helper_the_command_detached_on_purpose_survives_its_normal_exit(tmp_path: Path) -> None:
    """``git gc --auto``, fsmonitor and credential-cache daemons outlive the command that started them."""
    import signal

    from abt.packages.cli_runner import run_capped

    pid_file = tmp_path / "helper.pid"
    code = (
        "import subprocess, sys;"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL);"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))"
    )

    result = run_capped(_py(code), timeout=30, env=dict(os.environ))
    helper = int(pid_file.read_text())
    try:
        assert result.returncode == 0
        time.sleep(0.5)  # a killed process stays a zombie, visible to os.kill, until init reaps it
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(helper)], capture_output=True, text=True).stdout.strip()
        assert state and not state.startswith("Z"), "the helper was killed with the command"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(helper, signal.SIGKILL)


def test_a_helper_that_keeps_the_output_pipe_open_does_not_hang_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.packages import tool_executors
    from abt.packages.cli_runner import run_capped

    monkeypatch.setattr(tool_executors, "_PIPE_GRACE_SECONDS", 0.3)
    code = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])"

    started = time.monotonic()
    result = run_capped(_py(code), timeout=30, env=dict(os.environ))

    assert result.returncode == 0
    assert time.monotonic() - started < 25


def test_a_helper_in_its_own_session_that_keeps_the_output_pipe_open_does_not_hang_the_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Killing the process group cannot reach it, and closing a pipe waits for the read blocked on it."""
    import signal
    import threading

    from abt.packages import tool_executors
    from abt.packages.cli_runner import run_capped

    monkeypatch.setattr(tool_executors, "_PIPE_GRACE_SECONDS", 0.3)
    pid_file = tmp_path / "helper.pid"
    code = (
        "import subprocess, sys;"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True);"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))"
    )
    done: list[object] = []
    caller = threading.Thread(
        target=lambda: done.append(run_capped(_py(code), timeout=30, env=dict(os.environ))), daemon=True
    )
    try:
        caller.start()
        caller.join(timeout=20)

        assert not caller.is_alive(), "run_capped is still waiting for the helper's pipe"
        assert done[0].returncode == 0
    finally:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError, ValueError):
            os.kill(int(pid_file.read_text()), signal.SIGKILL)


def test_a_nonzero_exit_that_also_overflowed_stdout_keeps_its_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only a command the cap stopped is forgiven its exit status; one that failed by itself is a failure."""
    from abt.packages import cli_runner, tool_executors

    real_drain = tool_executors._drain

    def late_drain(stream, into, proc):
        proc.wait()  # the command is gone before its output is read
        real_drain(stream, into, proc)

    monkeypatch.setattr(tool_executors, "_drain", late_drain)
    monkeypatch.setattr(cli_runner, "MAX_CAPTURE_BYTES", 100)
    monkeypatch.setenv("ABT_TOOL_MAX_OUTPUT_BYTES", "100")
    monkeypatch.setattr("abt.packages.tool_output._save_full_output", lambda text, **_: tmp_path / "saved.txt")
    code = "import sys; sys.stdout.write('x' * 5000); sys.stderr.write('boom'); sys.exit(3)"

    result = cli_runner.run_capped(_py(code), timeout=30, env=dict(os.environ))
    out = run_argv(_py(code), timeout=30)

    assert (result.returncode, result.truncated) == (3, False)
    assert out.startswith("[ERROR] Command failed (exit 3)")
