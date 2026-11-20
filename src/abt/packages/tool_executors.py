"""Runs ``@isolated_tool`` tools in a ``uv`` virtualenv, the way Airflow's ``PythonVirtualenvOperator`` does.

The environment holds the tool's requirements. It is built the first time an agent run calls the tool and deleted
when the run (handlers included) is over. ``uv`` keeps wheels in its own cache, so a build takes a fraction of a
second once warm and there is nothing of ours to lock or clean up.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from pydantic_core import to_jsonable_python

from abt.contracts.tools import IsolatedRunScope, IsolatedToolCall, ToolIsolation, current_isolated_run
from abt.infra.subprocess_policy import BASE_ENV, MAX_CAPTURE_BYTES
from abt.log import get_logger
from abt.packages.errors import IsolatedToolError

logger = get_logger(__name__)

_PROTOCOL = 1
_WORKER = Path(__file__).with_name("_isolated_worker.py")
_STDERR_TAIL_BYTES = 16 * 1024
#: How long a reader may take to see the end of a pipe after its process is gone.
_PIPE_GRACE_SECONDS = 5
#: One ``uv venv`` or ``uv pip install`` step. Generous, since a cold cache can mean hundreds of megabytes of wheels, but
#: finite: a stalled index or a hung build would otherwise hold the run's worker for good.
_UV_STEP_TIMEOUT_SECONDS = 15 * 60
#: Written last, so a build that was interrupted is never mistaken for a finished one.
_READY = ".ready"


def _uv_env() -> dict[str, str]:
    # uv shells out to git for git requirements: it needs the host's git config, ssh agent and credential helpers.
    names = {*BASE_ENV, "SSH_AUTH_SOCK", *(n for n in os.environ if n.startswith(("UV_", "GIT_")))}
    return {name: os.environ[name] for name in names if name in os.environ}


def _tool_env(iso: ToolIsolation, bin_dir: Path) -> dict[str, str]:
    """What the tool's process gets: the passthrough set and its declared variables, never uv's settings."""
    env = {name: os.environ[name] for name in {*BASE_ENV, *iso.env} if name in os.environ}
    env["PATH"] = os.pathsep.join(filter(None, [str(bin_dir), env.get("PATH")]))  # a `python` the tool spawns is ours
    return env


# --- process handling ------------------------------------------------------------------------------------------


@dataclass
class _Collected:
    """Bytes read from one pipe: the head up to *limit* (``overflowed`` when there was more) or the last *limit*."""

    limit: int
    keep_tail: bool = False
    data: bytearray = field(default_factory=bytearray)
    overflowed: bool = False
    #: A head-limited pipe stopped a process that was still running (one that had already exited keeps its status).
    stopped_child: bool = False


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    # The worker leads its own session. While any member lives, the kernel keeps the id from being reused.
    # macOS answers EPERM, not ESRCH, for a group whose members are all already dead: nothing is left to signal.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()  # Windows has no process groups


def _drain(stream: IO[bytes], into: _Collected, proc: subprocess.Popen[bytes]) -> None:
    """Read *stream* to EOF without holding more than ``into.limit`` bytes; a head-limited pipe kills the worker."""
    while chunk := stream.read1(65536):
        into.data += chunk
        if len(into.data) > into.limit:
            if into.keep_tail:
                del into.data[: len(into.data) - into.limit]
            else:
                into.overflowed = True
                into.stopped_child = proc.poll() is None
                _kill_group(proc)
                return


def _feed(proc: subprocess.Popen[bytes], payload: bytes) -> None:
    try:
        assert proc.stdin is not None
        proc.stdin.write(payload)
    except BrokenPipeError:
        pass  # the process died before reading; its exit status and stderr say why
    finally:
        with contextlib.suppress(OSError):
            assert proc.stdin is not None
            proc.stdin.close()


def _close_pipes(proc: subprocess.Popen[bytes], readers: list[threading.Thread]) -> None:
    """What ``Popen.__exit__`` does, minus the hang: closing a pipe waits for a read that is blocked on it.

    A helper that started its own session still holds the pipes after the group was killed; its reader is a daemon
    thread, so it is left behind with its pipe until the helper lets go, and the call returns.
    """
    for index, stream in enumerate((proc.stdout, proc.stderr)):
        if stream is not None and not (index < len(readers) and readers[index].is_alive()):
            stream.close()
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    proc.wait()


def spawn_and_collect(
    cmd: list[str],
    env: dict[str, str],
    request: bytes | None,
    *,
    max_output: int,
    scope: IsolatedRunScope | None,
    timeout: float | None = None,
    cwd: str | None = None,
    kill_on_exit: bool = True,
) -> tuple[_Collected, _Collected, int | None]:
    """Run *cmd* once; returns ``(stdout, stderr tail, returncode)``.

    *request* is written to the process's stdin; ``None`` gives it ``/dev/null`` instead of the caller's own stdin.

    The process group is killed on the way out, so nothing the command left behind outlives it, and when the
    run ends first (*scope* closes), so does a command that is still going. Past *timeout* seconds the group
    is killed and ``subprocess.TimeoutExpired`` is raised.

    With *kill_on_exit* ``False`` a command that ends by itself leaves what it started alone: a helper it
    detached on purpose (``git gc --auto``, an fsmonitor or credential-cache daemon, an ssh ``ControlPersist``
    master) is not ours to stop. Only a helper that still holds the output pipes open after the command is gone
    is stopped, since the read would never end. The group is killed as usual on timeout, Ctrl-C, a cancelled
    caller and when the output cap is reached.
    """
    stdout, stderr = _Collected(max_output), _Collected(_STDERR_TAIL_BYTES, keep_tail=True)
    threads: list[threading.Thread] = []
    proc = subprocess.Popen(  # noqa: S603  # argv list, never a shell; callers pass uv, a worker python or a CLI they validated
        cmd,
        stdin=subprocess.DEVNULL if request is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None and proc.stderr is not None
        withdraw = scope.add_cleanup(lambda: _kill_group(proc)) if scope is not None else (lambda: None)
        threads = [
            threading.Thread(target=_drain, args=(proc.stdout, stdout, proc), daemon=True),
            threading.Thread(target=_drain, args=(proc.stderr, stderr, proc), daemon=True),
        ]
        if request is not None:
            threads.append(threading.Thread(target=_feed, args=(proc, request), daemon=True))
        for thread in threads:
            thread.start()
        try:
            proc.wait(timeout=timeout)
        finally:
            withdraw()
            if kill_on_exit or proc.poll() is None:
                _kill_group(proc)  # also on Ctrl-C or a cancelled caller
            proc.wait()
            if kill_on_exit:
                # A child forked while the first signal was in flight outlives it. While any member lives the group
                # id is reserved, so this reaches it; with none left it signals a gone group (ESRCH, suppressed),
                # and only a pid recycled within these microseconds could be hit.
                _kill_group(proc)
        for thread in threads:
            thread.join(timeout=_PIPE_GRACE_SECONDS)
        if not kill_on_exit and any(thread.is_alive() for thread in threads):
            _kill_group(proc)  # something that outlived the command still holds its output pipes
            for thread in threads:
                thread.join(timeout=_PIPE_GRACE_SECONDS)
    finally:
        _close_pipes(proc, threads)
    return stdout, stderr, proc.returncode


def _interpret(tool_name: str, stdout: bytes, tail: str, returncode: int | None) -> Any:
    from langchain_core.tools import ToolException

    try:
        reply = json.loads(stdout)
    except ValueError:
        raise IsolatedToolError(
            f"isolated tool {tool_name!r} exited with {returncode} without a result:\n{tail[-2000:]}"
        ) from None
    if reply.get("ok"):
        return reply.get("result")
    if reply.get("tool_exception"):
        raise ToolException(reply.get("message", ""))
    detail = reply.get("traceback") or tail[-2000:]
    raise IsolatedToolError(f"{reply.get('type', 'Error')}: {reply.get('message', '')}\n{detail}".rstrip())


def run_worker_command(
    cmd: list[str], env: dict[str, str], call: IsolatedToolCall, scope: IsolatedRunScope | None = None
) -> Any:
    """Run the worker protocol over *cmd* and return the tool's result, or raise what went wrong."""
    import abt.isolation as isolation_module
    import abt.tools as tools_module

    request = json.dumps(
        {
            "protocol": _PROTOCOL,
            "parent": os.getpid(),
            "module": str(call.module_file),
            "shim": str(Path(isolation_module.__file__)),
            "tools": str(Path(tools_module.__file__)),
            "tool": call.tool_name,
            "args": to_jsonable_python(call.arguments),
            "credentials": call.credentials,
        }
    ).encode()
    stdout, stderr, returncode = spawn_and_collect(cmd, env, request, max_output=MAX_CAPTURE_BYTES, scope=scope)
    if stdout.overflowed:
        raise IsolatedToolError(f"isolated tool {call.tool_name!r} returned more than {MAX_CAPTURE_BYTES} bytes")
    tail = stderr.data.decode(errors="replace")
    if tail:
        logger.debug("isolated tool %r stderr:\n%s", call.tool_name, tail)
    return _interpret(call.tool_name, bytes(stdout.data), tail, returncode)


# --- the uv executor ----------------------------------------------------------------------------------------------


def _uv() -> str:
    found = shutil.which("uv")
    if found is None:
        raise IsolatedToolError(
            "@isolated_tool tools need `uv` on PATH, and it was not found; there is no pip fallback. "
            "Install it with `pip install uv` or see https://docs.astral.sh/uv/getting-started/installation/"
        )
    return found


def _langchain_core_pin() -> str:
    # The tool module imports langchain_core where it runs; the host's version keeps both sides alike.
    return f"langchain-core=={importlib.metadata.version('langchain-core')}"


def _python(env_dir: Path) -> Path:
    return env_dir / "bin" / "python"


def _env_key(iso: ToolIsolation) -> str:
    # Only what shapes the environment: tools that differ in env= or credentials= share one.
    return hashlib.sha256(json.dumps([iso.requires, iso.python]).encode()).hexdigest()[:16]


class UvExecutor:
    """One ``uv`` virtualenv per distinct requirement set and agent run; a call outside a run gets its own."""

    @staticmethod
    def check() -> None:
        """Fail now, with the install hint, when ``uv`` is missing; the environment itself is built on first use."""
        _uv()

    @staticmethod
    def _uv_step(args: list[str], iso: ToolIsolation, scope: IsolatedRunScope | None) -> None:
        cmd = [_uv(), *args, "--quiet"]
        logger.debug("isolated environment: %s", " ".join(cmd))
        try:
            _out, stderr, returncode = spawn_and_collect(
                cmd, _uv_env(), b"", max_output=1024, scope=scope, timeout=_UV_STEP_TIMEOUT_SECONDS
            )
        except subprocess.TimeoutExpired:
            raise IsolatedToolError(
                f"cannot build the environment for {list(iso.requires)}: `uv {args[0]}` did not finish in "
                f"{_UV_STEP_TIMEOUT_SECONDS // 60} minutes and was stopped. Check the package index and network "
                "access, then run again."
            ) from None
        if returncode != 0:
            detail = stderr.data.decode(errors="replace").strip()
            if "langchain-core" in detail:  # a typo'd package must not be blamed on the pin
                detail += (
                    f"\nabt adds {_langchain_core_pin()} to every isolated environment, "
                    "so a requirement that conflicts with it cannot be installed."
                )
            raise IsolatedToolError(f"cannot build the environment for {list(iso.requires)}:\n{detail}")

    def _build(self, iso: ToolIsolation, env_dir: Path, scope: IsolatedRunScope | None) -> None:
        python = iso.python or f"{sys.version_info.major}.{sys.version_info.minor}"
        started = time.monotonic()
        try:
            shutil.rmtree(env_dir, ignore_errors=True)  # an earlier attempt may have left a half-built one
            self._uv_step(["venv", "--python", python, str(env_dir)], iso, scope)
            packages = [*iso.requires, _langchain_core_pin()]
            self._uv_step(["pip", "install", "--python", str(_python(env_dir)), *packages], iso, scope)
            (env_dir / _READY).touch()
        except BaseException:
            shutil.rmtree(env_dir, ignore_errors=True)
            raise
        logger.info("built the isolated environment for %s in %.1fs", list(iso.requires), time.monotonic() - started)

    def _env_for(self, root: Path, iso: ToolIsolation, scope: IsolatedRunScope | None) -> Path:
        env_dir = root / _env_key(iso)
        build_lock = scope.build_lock if scope is not None else contextlib.nullcontext()
        with build_lock:  # concurrent first calls share one build
            if not (env_dir / _READY).exists():
                self._build(iso, env_dir, scope)
        return env_dir

    def _run_in(self, root: Path, iso: ToolIsolation, call: IsolatedToolCall, scope: IsolatedRunScope | None) -> Any:
        env_dir = self._env_for(root, iso, scope)
        return run_worker_command(
            [str(_python(env_dir)), "-I", str(_WORKER)], _tool_env(iso, env_dir / "bin"), call, scope
        )

    def run(self, isolation: ToolIsolation, call: IsolatedToolCall) -> Any:
        scope = current_isolated_run.get()
        if scope is not None:
            return self._run_in(scope.directory(), isolation, call, scope)
        logger.warning(
            "isolated tool %r called outside an agent run: building an environment for this call alone", call.tool_name
        )
        with tempfile.TemporaryDirectory(prefix="abt-isolated-") as root:
            return self._run_in(Path(root), isolation, call, None)


__all__ = ["UvExecutor", "run_worker_command"]
