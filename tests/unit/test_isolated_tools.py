"""``@isolated_tool`` tools: declaration, manifest record, executors, worker protocol, registry wiring."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import textwrap
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain.tools import ToolRuntime
from langchain_core.tools import ToolException, tool

from abt import isolated_tool
from abt.contracts import tools as contracts_tools
from abt.contracts.tools import (
    IsolatedRunScope,
    IsolatedToolCall,
    ToolIsolation,
    ToolResource,
    current_isolated_run,
    isolated_run_scope,
)
from abt.exceptions import CompilationError
from abt.infra.module_loader import load_module_from_path
from abt.packages import isolated_tools, tool_executors
from abt.packages.errors import IsolatedToolError
from abt.packages.isolated_tools import build_isolation, wrap_isolated_tool
from abt.packages.tool_executors import UvExecutor, run_worker_command
from abt.runtime.tool_registry import ManifestToolRegistry, ToolRegistry, build_tool_resources

_TOOLS = textwrap.dedent(
    '''
    import os
    from datetime import date

    from langchain_core.tools import ToolException, tool

    from abt import isolated_tool


    @isolated_tool(requires=["humanize>=4"], env=["ABT_TEST_DECLARED"], credentials=["svc"])
    def probe(day: date, n: int = 1) -> dict:
        """Report what the worker sees."""
        print("stray stdout from user code")
        return {
            "day_type": type(day).__name__,
            "n": n,
            "declared": os.environ.get("ABT_TEST_DECLARED"),
            "undeclared": os.environ.get("ABT_TEST_UNDECLARED"),
            "token": isolated_tool.credentials("svc").get("token"),
        }


    @isolated_tool(requires=["humanize>=4"])
    def refuses(message: str) -> str:
        """Raise a ToolException."""
        raise ToolException(message)


    @isolated_tool(requires=["humanize>=4"])
    def crashes() -> str:
        """Raise an unexpected error."""
        raise ValueError("boom")


    @isolated_tool(requires=["humanize>=4"])
    async def fetch(n: int) -> int:
        """Async tool."""
        return n + 1


    @isolated_tool(requires=["humanize>=4"])
    def huge() -> str:
        """A reply far over the cap."""
        return "x" * 5_000_000


    @isolated_tool(requires=["humanize>=4"])
    def chatty() -> str:
        """Writes more to stderr than a pipe holds."""
        import sys

        sys.stderr.write("e" * 2_000_000)
        return "done"
    '''
)


@pytest.fixture
def tools_file(tmp_path: Path) -> Path:
    path = tmp_path / "tools" / "iso_tools.py"
    path.parent.mkdir()
    path.write_text(_TOOLS)
    return path


class _FakeExecutor:
    """An executor that records what it was asked and answers from a function."""

    def __init__(self, answer: Any = "from fake") -> None:
        self.answer = answer
        self.checked = 0
        self.calls: list[IsolatedToolCall] = []

    def check(self) -> None:
        self.checked += 1

    def run(self, isolation: ToolIsolation, call: IsolatedToolCall) -> Any:
        self.calls.append(call)
        return self.answer(call) if callable(self.answer) else self.answer


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeExecutor:
    executor = _FakeExecutor()
    monkeypatch.setattr(isolated_tools, "_EXECUTOR", executor)
    return executor


def _iso(*requires: str, **kw: object) -> ToolIsolation:
    return build_isolation({"requires": list(requires) or ["humanize>=4"], **kw})


# --- decorator ------------------------------------------------------------------------------------------------


def test_isolated_tool_makes_a_tool_tagged_with_its_declaration() -> None:
    def base(x: int) -> int:
        """t"""
        return x

    t = isolated_tool(requires=["humanize>=4"], env=["A"], credentials=["svc"])(base)
    assert t.name == "base"
    assert t.metadata["abt_isolation"]["requires"] == ["humanize>=4"]
    assert t.metadata["abt_isolation"]["env"] == ["A"]


def test_a_tool_object_cannot_be_made_isolated_again() -> None:
    @tool
    def base(x: int) -> int:
        """t"""
        return x

    with pytest.raises(TypeError, match="remove the @tool"):
        isolated_tool(requires=["humanize>=4"])(base)


@pytest.mark.parametrize("bad", ["humanize", [1]])
def test_isolated_requires_must_be_a_list_of_strings(bad: object) -> None:
    with pytest.raises(TypeError, match="list of strings"):
        isolated_tool(requires=bad)  # type: ignore[arg-type]  # the wrong type is what is under test


# --- declaration -> manifest record --------------------------------------------------------------------------


def test_requirements_are_normalised_sorted_and_deduplicated() -> None:
    a = _iso("Pandas>=2", "humanize>=4", "pandas>=2")
    assert a.requires == ("humanize>=4", "pandas>=2")
    assert a == _iso("humanize>=4", "pandas>=2")


@pytest.mark.parametrize(
    ("declaration", "match"),
    [
        ({"requires": []}, "at least one"),
        ({"requires": ["!!"]}, "invalid requirement"),
        ({"requires": ["pkg @ https://example.com/pkg.whl"]}, "only git\\+https and git\\+ssh"),
        ({"requires": ["pkg @ file:///tmp/pkg"]}, "only git\\+https and git\\+ssh"),
        ({"requires": ["pkg @ git+https://github.com/o/r.git"]}, "pin a tag or commit"),
        ({"requires": ["pkg @ git+https://tok:x-oauth@github.com/o/r.git@v1"]}, "remove the credentials"),
        ({"requires": ["pkg @ git+https://ghp_secret@github.com/o/r.git@v1"]}, "remove the credentials"),
        ({"requires": ["pkg @ git+ssh://bob@github.com/o/r.git@v1"]}, "remove the credentials"),
        ({"requires": ["pkg @ git+https://github.com/o/r.git@v1#egg=x"]}, "only '#subdirectory="),
        ({"requires": ["--index-url=https://evil.example"]}, "invalid requirement"),
        ({"requires": ["humanize"], "python": "three"}, "invalid @isolated_tool declaration"),
    ],
)
def test_bad_declarations_are_rejected(declaration: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        build_isolation(declaration)


@pytest.mark.parametrize(
    "requirement",
    [
        "pkg @ git+https://github.com/org/repo.git@v1.2.3",
        "pkg @ git+https://github.com/org/repo.git@006ae84d651846c944331fff78e340701fe58562",
        "pkg @ git+ssh://git@github.com/org/repo.git@v1.2.3",
        "pkg @ git+https://github.com/org/mono.git@v1.2.3#subdirectory=libs/pkg",
        "pkg @ git+https://github.com/org/repo.git@releases/v1.4.0",
    ],
)
def test_git_requirements_pinned_to_a_ref_are_accepted(requirement: str) -> None:
    assert _iso("humanize>=4", requirement).requires == tuple(sorted(["humanize>=4", requirement]))


def test_a_token_in_a_url_is_not_echoed_in_the_error() -> None:
    with pytest.raises(ValueError, match="remove the credentials") as exc:
        build_isolation({"requires": ["pkg @ git+https://ghp_secret@github.com/o/r.git@v1"]})
    assert "ghp_secret" not in str(exc.value)


@pytest.mark.parametrize("suffix", ["?token=s3cret", "#token=s3cret", "?x=1#subdirectory=a&token=s3cret"])
def test_a_token_in_a_url_query_or_fragment_is_not_echoed_in_the_error(suffix: str) -> None:
    with pytest.raises(ValueError) as exc:
        build_isolation({"requires": [f"pkg @ git+https://github.com/o/r.git@v1{suffix}"]})
    assert "s3cret" not in str(exc.value)


def test_requires_may_be_a_generator() -> None:
    def base(x: int) -> int:
        """t"""
        return x

    declared = isolated_tool(requires=(r for r in ["humanize>=4"]))(base)
    assert declared.metadata["abt_isolation"]["requires"] == ["humanize>=4"]


def test_git_requirement_names_are_canonicalised() -> None:
    assert _iso("My_Pkg @ git+https://github.com/o/r.git@v1").requires == (
        "my-pkg @ git+https://github.com/o/r.git@v1",
    )


def test_runtime_filled_parameters_and_artifact_format_cannot_be_isolated() -> None:
    @isolated_tool(requires=["humanize>=4"])
    def needs_runtime(x: int, runtime: ToolRuntime) -> str:
        """t"""
        return "x"

    @isolated_tool(requires=["humanize>=4"], response_format="content_and_artifact")
    def artifact(x: int) -> tuple[str, int]:
        """t"""
        return "x", 1

    assert "runtime" in isolated_tools.validate_isolated_tool(needs_runtime)[0]
    assert "content_and_artifact" in isolated_tools.validate_isolated_tool(artifact)[0]


def test_variadic_parameters_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "variadic.py"
    path.write_text(
        "from abt import isolated_tool\n\n"
        '@isolated_tool("variadic", requires=["humanize>=4"], description="d")\n'
        "def variadic(x: int, **extra) -> int:\n    return x\n"
    )
    assert any("**kwargs" in p for p in isolated_tools.validate_isolated_tool(load_module_from_path(path).variadic))


def test_isolation_is_refused_on_windows_at_compile(tools_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(isolated_tools.sys, "platform", "win32")
    assert "Windows" in isolated_tools.validate_isolated_tool(load_module_from_path(tools_file).probe)[0]


def test_manifest_records_isolation_and_roundtrips(tools_file: Path) -> None:
    registry = ToolRegistry()
    registry.add_module_tools(load_module_from_path(tools_file), origin="project", file="iso_tools.py")
    probe = build_tool_resources(registry)["probe"]
    assert probe.isolation is not None and probe.isolation.credentials == ("svc",)
    assert ToolResource.model_validate(probe.model_dump()) == probe


def test_invalid_isolated_tool_fails_compile_with_its_own_code(tmp_path: Path) -> None:
    path = tmp_path / "bad.py"
    path.write_text(
        "from abt import isolated_tool\n\n"
        '@isolated_tool(requires=["pkg @ https://example.com/p.whl"])\ndef t(x: int) -> int:\n    """t"""\n    return x\n'
    )
    registry = ToolRegistry()
    registry.add_module_tools(load_module_from_path(path), origin="project", file="bad.py")
    with pytest.raises(CompilationError, match="only git") as exc:
        build_tool_resources(registry)
    assert exc.value.code == "E_ISOLATED_TOOL"


def test_isolated_tools_of_a_package_init_module_are_rejected_at_compile(tools_file: Path) -> None:
    registry = ToolRegistry()
    registry.add_module_tools(load_module_from_path(tools_file), origin="package:pkg", file="__init__.py")
    with pytest.raises(CompilationError, match="__init__.py") as exc:
        build_tool_resources(registry)
    assert exc.value.code == "E_ISOLATED_TOOL"


# --- the uv executor -------------------------------------------------------------------------------------------


@pytest.fixture
def with_uv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_executors.shutil, "which", lambda name: "/bin/uv")


def test_missing_uv_is_a_named_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_executors.shutil, "which", lambda name: None)
    with pytest.raises(IsolatedToolError, match="need `uv` on PATH"):
        UvExecutor.check()


def _spawn(monkeypatch: pytest.MonkeyPatch, results: list[tuple[int, str]]) -> list[list[str]]:
    """Fake the process layer: each call answers ``(returncode, stderr)`` in turn."""
    calls: list[list[str]] = []

    def spawn(cmd, env, request, *, max_output, scope, timeout=None):
        calls.append(cmd)
        code, err = results[min(len(calls) - 1, len(results) - 1)]
        if cmd[1] == "venv":
            Path(cmd[-2]).mkdir(parents=True)
        stderr = tool_executors._Collected(1000, keep_tail=True)
        stderr.data += err.encode()
        return tool_executors._Collected(1), stderr, code

    monkeypatch.setattr(tool_executors, "spawn_and_collect", spawn)
    return calls


def test_an_environment_is_a_venv_plus_the_requirements(
    with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _spawn(monkeypatch, [(0, "")])
    iso = _iso("humanize>=4", "pandas")
    assert iso.python is None  # the host's version is resolved when the environment is built, not at compile
    env_dir = tmp_path / "env"
    UvExecutor()._build(iso, env_dir, None)
    venv, install = calls
    host = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert venv[:5] == ["/bin/uv", "venv", "--python", host, str(env_dir)]
    assert install[1:5] == ["pip", "install", "--python", f"{env_dir}/bin/python"]
    assert install[5:7] == ["humanize>=4", "pandas"] and install[7].startswith("langchain-core==")
    assert (env_dir / ".ready").exists()


def test_a_declared_python_is_used(with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _spawn(monkeypatch, [(0, "")])
    UvExecutor()._build(_iso(python="3.11"), tmp_path / "env", None)
    assert calls[0][2:4] == ["--python", "3.11"]


def test_a_failed_build_says_why_once_and_leaves_nothing_behind(
    with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _spawn(monkeypatch, [(1, "error sending request for url")])
    env_dir = tmp_path / "env"
    with pytest.raises(IsolatedToolError, match="error sending request"):
        UvExecutor()._build(_iso(), env_dir, None)
    assert len(calls) == 1 and not env_dir.exists()  # uv retries its own downloads; abt does not retry again


def test_a_requirement_that_conflicts_with_langchain_core_explains_it(
    with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _spawn(monkeypatch, [(1, "No solution found: pydantic<2 and langchain-core==1.6 depend on conflicting pydantic")])
    with pytest.raises(IsolatedToolError, match=r"adds langchain-core==\S+ to every isolated environment"):
        UvExecutor()._build(_iso("pydantic<2"), tmp_path / "env", None)


def test_a_typo_is_not_blamed_on_the_langchain_core_pin(
    with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _spawn(monkeypatch, [(1, "No solution found: humanizee was not found in the package registry")])
    with pytest.raises(IsolatedToolError) as exc:
        UvExecutor()._build(_iso("humanizee"), tmp_path / "env", None)
    assert "was not found in the package registry" in str(exc.value) and "langchain-core" not in str(exc.value)


def test_an_interrupted_build_is_never_taken_for_a_finished_one(
    with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    steps: list[list[str]] = []

    def spawn(cmd, env, request, *, max_output, scope, timeout=None):
        steps.append(cmd)
        if cmd[1] == "venv":  # the interpreter exists after this step, the packages do not
            Path(cmd[-2]).joinpath("bin").mkdir(parents=True)
            Path(cmd[-2], "bin", "python").touch()
            return tool_executors._Collected(1), tool_executors._Collected(1), 0
        raise OSError("too many open files")

    monkeypatch.setattr(tool_executors, "spawn_and_collect", spawn)
    executor = UvExecutor()
    env_dir = tmp_path / "env"
    with pytest.raises(OSError, match="too many open files"):
        executor._build(_iso(), env_dir, None)
    assert not env_dir.exists()


def _call(tools_file: Path) -> IsolatedToolCall:
    return IsolatedToolCall(module_file=tools_file, tool_name="refuses", arguments={"message": "m"})


def _fake_builds(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Replace the uv build with a directory whose ``bin/python`` starts the host interpreter; returns what was built."""
    built: list[Path] = []

    def build(self: UvExecutor, iso: ToolIsolation, env_dir: Path, scope: Any) -> None:
        (env_dir / "bin").mkdir(parents=True)
        launcher = env_dir / "bin" / "python"  # a launcher, not a symlink: that keeps the host's site-packages in reach
        launcher.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
        launcher.chmod(0o755)
        (env_dir / ".ready").touch()
        built.append(env_dir)

    monkeypatch.setattr(UvExecutor, "_build", build)
    return built


def test_a_run_builds_its_environment_once_and_wipes_it_when_it_ends(
    monkeypatch: pytest.MonkeyPatch, tools_file: Path
) -> None:
    built = _fake_builds(monkeypatch)
    scope = IsolatedRunScope()
    token = current_isolated_run.set(scope)
    try:
        for _ in range(3):
            with pytest.raises(ToolException, match="m"):
                UvExecutor().run(_iso(), _call(tools_file))
    finally:
        current_isolated_run.reset(token)
    assert len(built) == 1 and built[0].exists()
    scope.close()
    assert not built[0].exists()
    with pytest.raises(RuntimeError, match="has ended"):
        scope.directory()


def test_tools_that_differ_only_in_env_or_credentials_share_an_environment(
    monkeypatch: pytest.MonkeyPatch, tools_file: Path
) -> None:
    built = _fake_builds(monkeypatch)
    with isolated_run_scope():
        for iso in (_iso(), _iso(env=["A"]), _iso(credentials=["svc"])):
            with pytest.raises(ToolException):
                UvExecutor().run(iso, _call(tools_file))
        with pytest.raises(ToolException):
            UvExecutor().run(_iso("humanize>=5"), _call(tools_file))
    assert len(built) == 2


def test_two_runs_do_not_share_an_environment(monkeypatch: pytest.MonkeyPatch, tools_file: Path) -> None:
    built = _fake_builds(monkeypatch)
    for _ in range(2):
        with isolated_run_scope(), pytest.raises(ToolException):
            UvExecutor().run(_iso(), _call(tools_file))
    assert len(built) == 2 and built[0] != built[1] and not any(p.exists() for p in built)


def test_a_run_inside_a_run_joins_it(monkeypatch: pytest.MonkeyPatch, tools_file: Path) -> None:
    built = _fake_builds(monkeypatch)
    with isolated_run_scope() as outer:
        with isolated_run_scope() as inner:
            assert inner is outer
            with pytest.raises(ToolException):
                UvExecutor().run(_iso(), _call(tools_file))
        assert built[0].exists()  # the inner block did not end the run
    assert not built[0].exists()


def test_a_call_outside_a_run_gets_an_environment_of_its_own(monkeypatch: pytest.MonkeyPatch, tools_file: Path) -> None:
    built = _fake_builds(monkeypatch)
    with pytest.raises(ToolException):
        UvExecutor().run(_iso(), _call(tools_file))
    assert len(built) == 1 and not built[0].exists()


def test_concurrent_first_calls_of_a_run_share_one_build(monkeypatch: pytest.MonkeyPatch, tools_file: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    built = _fake_builds(monkeypatch)
    real_build = UvExecutor._build

    def slow_build(self: UvExecutor, iso: ToolIsolation, env_dir: Path, scope: Any) -> None:
        time.sleep(0.2)
        real_build(self, iso, env_dir, scope)

    monkeypatch.setattr(UvExecutor, "_build", slow_build)
    executor = UvExecutor()
    with isolated_run_scope() as scope, ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(executor._env_for, scope.directory(), _iso(), scope) for _ in range(4)]
        assert len({f.result() for f in futures}) == 1
    assert len(built) == 1


def test_ending_a_run_stops_a_worker_that_is_still_going() -> None:
    import threading

    scope = IsolatedRunScope()
    done: list[Any] = []

    def call() -> None:
        done.append(
            tool_executors.spawn_and_collect(
                ["sh", "-c", "echo $$ > /dev/stderr; sleep 60"],
                {"PATH": "/bin:/usr/bin"},
                b"",
                max_output=1000,
                scope=scope,
            )
        )

    thread = threading.Thread(target=call)
    thread.start()
    time.sleep(0.5)
    started = time.monotonic()
    scope.close()  # the run ended while the call was in flight
    thread.join(timeout=10)
    assert not thread.is_alive() and time.monotonic() - started < 5
    assert done and done[0][2] != 0  # killed, not finished


def _wait_until_gone(pid: int | str, *, timeout: float = 15) -> bool:
    """Whether *pid* is gone (or a zombie) within *timeout*; SIGKILL returns before its target has finished dying."""
    import subprocess

    deadline = time.monotonic() + timeout
    while True:
        state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
        if state == "" or state.startswith("Z"):
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)


def test_a_background_child_that_holds_no_pipe_does_not_outlive_its_worker(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    tool_executors.spawn_and_collect(
        ["sh", "-c", f"sleep 301 >/dev/null 2>&1 </dev/null & echo $! > {marker}; echo hi"],
        {"PATH": "/bin:/usr/bin"},
        b"",
        max_output=1000,
        scope=None,
    )
    pid = marker.read_text().strip()
    try:
        assert _wait_until_gone(pid), "the background child outlived its worker"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), 9)


def test_run_that_cannot_start_says_why(monkeypatch: pytest.MonkeyPatch, tools_file: Path) -> None:
    _fake_builds(monkeypatch)
    with isolated_run_scope(), pytest.raises(IsolatedToolError, match="without a result"):
        UvExecutor().run(
            _iso(), IsolatedToolCall(module_file=tools_file.with_name("missing.py"), tool_name="x", arguments={})
        )


# --- worker protocol (a real subprocess; the host interpreter stands in for uv's environment) ------------------


def _run(tools_file: Path, name: str, args: dict, **iso_kw: object) -> Any:
    iso = _iso(credentials=["svc"], env=["ABT_TEST_DECLARED"], **iso_kw)
    call = IsolatedToolCall(
        module_file=tools_file, tool_name=name, arguments=args, credentials={"svc": {"token": "t0k"}}
    )
    env = tool_executors._tool_env(iso, Path(sys.executable).parent)
    return run_worker_command([sys.executable, "-I", str(tool_executors._WORKER)], env, call)


def test_worker_rebuilds_argument_types_and_sees_only_declared_variables(
    tools_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ABT_TEST_DECLARED", "yes")
    monkeypatch.setenv("ABT_TEST_UNDECLARED", "secret")
    out = _run(tools_file, "probe", {"day": date(2026, 1, 1), "n": 2})
    assert out == {
        "day_type": "date",
        "n": 2,
        "declared": "yes",
        "undeclared": None,
        "token": "t0k",
    }


def test_uv_receives_the_git_credentials_the_tool_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_ASKPASS", "/bin/helper")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("ABT_TEST_UNDECLARED", "secret")
    env = tool_executors._uv_env()
    assert env["GIT_ASKPASS"] == "/bin/helper" and env["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
    assert "ABT_TEST_UNDECLARED" not in env


def test_prints_from_the_tool_cannot_corrupt_the_reply(tools_file: Path) -> None:
    assert _run(tools_file, "probe", {"day": "2026-01-01"})["n"] == 1


def test_tool_exception_stays_a_tool_exception(tools_file: Path) -> None:
    with pytest.raises(ToolException, match="nope"):
        _run(tools_file, "refuses", {"message": "nope"})


def test_unexpected_error_carries_type_and_traceback(tools_file: Path) -> None:
    with pytest.raises(IsolatedToolError, match="ValueError: boom"):
        _run(tools_file, "crashes", {})


def test_unknown_tool_name_is_reported(tools_file: Path) -> None:
    with pytest.raises(IsolatedToolError, match="not found"):
        _run(tools_file, "nope", {})


def test_isolated_tool_is_importable_inside_the_worker(tmp_path: Path) -> None:
    path = tmp_path / "api_tools.py"
    path.write_text(
        "from abt import isolated_tool\n\n"
        '@isolated_tool(requires=["humanize>=4"])\ndef shout(text: str) -> str:\n    """Upper-case."""\n'
        "    return text.upper()\n"
    )
    assert _run(path, "shout", {"text": "hi"}) == "HI"


def test_async_only_isolated_tool_runs_in_a_real_worker(tools_file: Path) -> None:
    assert _run(tools_file, "fetch", {"n": 1}) == 2


def test_oversized_result_is_cut_off_while_it_is_read(tools_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_executors, "MAX_CAPTURE_BYTES", 100000)
    with pytest.raises(IsolatedToolError, match="more than 100000 bytes"):
        _run(tools_file, "huge", {})


def test_a_worker_that_fills_the_stderr_pipe_does_not_hang(tools_file: Path) -> None:
    assert _run(tools_file, "chatty", {}) == "done"


def test_a_command_that_dies_before_the_worker_replies_says_why(tools_file: Path) -> None:
    with pytest.raises(IsolatedToolError, match="exited with 2 without a result:\nuv blew up"):
        run_worker_command(
            [sys.executable, "-c", "import sys; sys.stderr.write('uv blew up'); sys.exit(2)"], {}, _call(tools_file)
        )


# --- wrapping --------------------------------------------------------------------------------------------------


def test_wrapped_tool_keeps_its_schema_and_runs_through_the_executor(
    tools_file: Path, fake: _FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(isolated_tools, "_credentials", lambda iso: {})  # no active profile in a unit test
    probe = load_module_from_path(tools_file).probe
    before = probe.tool_call_schema.model_json_schema()
    iso = build_isolation(probe.metadata["abt_isolation"])
    fake.answer = lambda call: {"args": call.arguments, "tool": call.tool_name}

    wrap_isolated_tool(probe, iso, module_file=tools_file)

    assert probe.tool_call_schema.model_json_schema() == before
    assert fake.checked == 1  # uv's presence is checked when wrapped, before any run
    out = probe.invoke({"day": "2026-01-01", "n": 3})
    assert out == {"args": {"day": date(2026, 1, 1), "n": 3}, "tool": "probe"}
    assert fake.calls[0].module_file == tools_file


def test_async_tool_is_wrapped_too(tools_file: Path, fake: _FakeExecutor) -> None:
    fetch = load_module_from_path(tools_file).fetch
    fake.answer = lambda call: call.arguments["n"] + 100
    wrap_isolated_tool(fetch, build_isolation(fetch.metadata["abt_isolation"]), module_file=tools_file)
    assert asyncio.run(fetch.ainvoke({"n": 1})) == 101


def test_concurrent_arun_calls_work_as_the_code_interpreters_ptc_makes_them(
    tools_file: Path, fake: _FakeExecutor
) -> None:
    """PTC calls ``tool.arun`` on the bound tool, several at once; a sync isolated tool runs in the executor."""
    refuses = load_module_from_path(tools_file).refuses
    fake.answer = lambda call: f"ran {call.arguments['message']}"
    wrap_isolated_tool(refuses, build_isolation(refuses.metadata["abt_isolation"]), module_file=tools_file)

    async def fan_out() -> list[str]:
        return await asyncio.gather(*(refuses.arun({"message": f"m{i}"}) for i in range(6)))

    assert asyncio.run(fan_out()) == [f"ran m{i}" for i in range(6)]


def test_credentials_are_resolved_by_the_host_for_the_declared_namespaces(
    tools_file: Path, fake: _FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = SimpleNamespace(get_credentials=lambda ns: {"token": f"{ns}-token"})
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: profile)
    probe = load_module_from_path(tools_file).probe
    wrap_isolated_tool(probe, build_isolation(probe.metadata["abt_isolation"]), module_file=tools_file)
    probe.invoke({"day": "2026-01-01"})
    assert fake.calls[0].credentials == {"svc": {"token": "svc-token"}}


# --- registry --------------------------------------------------------------------------------------------------


def _resources(tools_file: Path) -> dict[str, ToolResource]:
    discovered = ToolRegistry()
    discovered.add_module_tools(load_module_from_path(tools_file), origin="project", file="iso_tools.py")
    return build_tool_resources(discovered)


def _registry(tmp_path: Path, tools_file: Path, resources: dict[str, ToolResource]) -> ManifestToolRegistry:
    return ManifestToolRegistry(resources, [], tools_dir=tools_file.parent, packages_dir=tmp_path / "pk")


def test_registry_hands_out_isolated_tools_wrapped(tmp_path: Path, tools_file: Path, fake: _FakeExecutor) -> None:
    registry = _registry(tmp_path, tools_file, _resources(tools_file))
    assert registry["refuses"].invoke({"message": "x"}) == "from fake"


def test_registry_never_hands_out_an_isolated_tool_when_uv_is_missing(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    def missing() -> None:
        raise IsolatedToolError("uv was not found")

    fake.check = missing  # type: ignore[method-assign]  # swapping the stub is the point of the test
    registry = _registry(tmp_path, tools_file, _resources(tools_file))
    assert registry.get("probe") is None
    assert any("uv was not found" in m for m in registry.failures_for("probe"))


def test_a_declaration_changed_since_compile_is_refused_at_run(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    resources = _resources(tools_file)
    changed = resources["refuses"].isolation.model_copy(update={"requires": ("humanize>=9",)})
    resources["refuses"] = resources["refuses"].model_copy(update={"isolation": changed})
    registry = _registry(tmp_path, tools_file, resources)
    assert registry.get("refuses") is None
    assert any("abt compile" in m for m in registry.failures_for("refuses"))


def test_an_isolated_tool_added_since_compile_is_refused_not_a_crash(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    resources = _resources(tools_file)
    resources.pop("crashes")  # as if the tool was added to the module after `abt compile`
    registry = _registry(tmp_path, tools_file, resources)
    assert registry.get("refuses") is not None  # loads the module
    assert registry.get("crashes") is None
    assert any("abt compile" in m for m in registry.failures_for("crashes"))


def test_dropping_isolated_since_compile_is_refused_not_run_in_the_host(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    resources = _resources(tools_file)
    plain = _TOOLS.replace('@isolated_tool(requires=["humanize>=4"])\ndef refuses', "@tool\ndef refuses")
    assert plain != _TOOLS
    tools_file.write_text(plain)
    registry = _registry(tmp_path, tools_file, resources)
    assert registry.get("refuses") is None
    assert any("abt compile" in m for m in registry.failures_for("refuses"))


def test_a_refused_tool_is_never_registered_but_its_neighbours_are(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    resources = _resources(tools_file)
    resources.pop("crashes")  # added after compile: refused, since the manifest never validated it
    registry = _registry(tmp_path, tools_file, resources)
    assert registry["refuses"].invoke({"message": "x"}) == "from fake"  # loads the module
    assert registry.get("crashes") is None
    assert any("abt compile" in m for m in registry.failures_for("crashes"))


def test_a_missing_uv_does_not_take_the_plain_tools_of_the_module_with_it(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    def missing() -> None:
        raise IsolatedToolError("uv was not found")

    fake.check = missing  # type: ignore[method-assign]  # swapping the stub is the point of the test
    tools_file.write_text(
        _TOOLS + '\n\n@tool\ndef plain() -> str:\n    """A tool that needs no isolation."""\n    return "ok"\n'
    )
    registry = _registry(tmp_path, tools_file, _resources(tools_file))
    assert registry["plain"].invoke({}) == "ok"
    assert registry.get("probe") is None
    assert any("uv was not found" in m for m in registry.failures_for("probe"))


# --- friendly import errors ------------------------------------------------------------------------------------


def test_top_level_import_of_an_isolated_library_says_where_it_belongs(tmp_path: Path) -> None:
    path = tmp_path / "heavy.py"
    path.write_text(
        "import library_only_in_the_tool_env\n"
        "from abt import isolated_tool\n\n"
        '@isolated_tool(requires=["library-only-in-the-tool-env"])\ndef t() -> str:\n    """t"""\n    return "x"\n'
    )
    with pytest.raises(RuntimeError, match="import the tool's libraries inside the function"):
        load_module_from_path(path)


def test_a_failing_import_in_a_plain_tool_gets_no_isolated_hint(tmp_path: Path) -> None:
    path = tmp_path / "plain.py"
    path.write_text("import library_that_is_not_installed\n")
    with pytest.raises(RuntimeError) as exc:
        load_module_from_path(path)
    assert "@isolated_tool" not in str(exc.value)


def test_a_tool_that_dies_after_starting_is_not_run_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "dies.py"
    marker = tmp_path / "runs"
    path.write_text(
        "import os, sys\nfrom abt import isolated_tool\n\n"
        '@isolated_tool(requires=["humanize>=4"])\ndef dies() -> str:\n    """t"""\n'
        f'    open({str(marker)!r}, "a").write("x")\n'
        '    sys.stderr.write("connection reset by peer\\n")\n    os._exit(1)\n'
    )
    _fake_builds(monkeypatch)
    with pytest.raises(IsolatedToolError, match="without a result"):
        UvExecutor().run(_iso(), IsolatedToolCall(module_file=path, tool_name="dies", arguments={}, credentials={}))
    assert marker.read_text() == "x"  # the stderr said "connection reset", and the call still ran exactly once


def test_interrupting_the_host_kills_the_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess

    marker = tmp_path / "pid"
    real_wait = subprocess.Popen.wait
    interrupted = {"done": False}

    def wait(self: Any, timeout: float | None = None) -> int:
        if not interrupted["done"]:
            interrupted["done"] = True
            deadline = time.monotonic() + 10
            # Let the worker write its pid before Ctrl-C arrives; the shell creates the file before it fills it.
            while not (marker.exists() and marker.read_text().strip()):
                assert time.monotonic() < deadline, "the worker never started"
            raise KeyboardInterrupt
        return real_wait(self, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", wait)
    with pytest.raises(KeyboardInterrupt):
        tool_executors.spawn_and_collect(
            ["sh", "-c", f"echo $$ > {marker}; sleep 60"],
            {"PATH": "/bin:/usr/bin"},
            b"",
            max_output=100,
            scope=None,
        )
    assert _wait_until_gone(int(marker.read_text())), "the worker outlived its interrupted host"


@pytest.mark.parametrize(
    "requirement",
    [
        "pkg @ git+https://github.com/o/r.git@main?x=1",
        "pkg @ git+https://github.com/o/r.git@-x",
    ],
)
def test_git_requirements_need_a_real_ref(requirement: str) -> None:
    with pytest.raises(ValueError):
        build_isolation({"requires": [requirement]})


def test_a_token_in_a_malformed_requirement_is_not_echoed() -> None:
    with pytest.raises(ValueError) as exc:
        build_isolation({"requires": ["foo @ git+https://tok123@host/o/r.git@v1 garbage"]})
    assert "tok123" not in str(exc.value)


def test_the_tool_process_never_receives_uv_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV_INDEX_PRIVATE_PASSWORD", "s3cret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("GIT_ASKPASS", "/bin/askpass")
    monkeypatch.setenv("UV_DECLARED", "kept")
    monkeypatch.setenv("ABT_TEST_UNDECLARED", "x")
    env = tool_executors._tool_env(_iso(env=["UV_DECLARED"]), Path("/env/bin"))
    assert env["UV_DECLARED"] == "kept" and env["PATH"].startswith("/env/bin" + __import__("os").pathsep)
    assert not {"UV_INDEX_PRIVATE_PASSWORD", "SSH_AUTH_SOCK", "GIT_ASKPASS", "ABT_TEST_UNDECLARED"} & set(env)


def test_concurrent_first_requests_never_get_an_unwrapped_tool(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    real_wrap = isolated_tools.wrap_isolated_tool

    def slow_wrap(*args: Any, **kwargs: Any) -> None:
        time.sleep(0.2)  # widens the window between registering a tool and wrapping it
        real_wrap(*args, **kwargs)

    monkeypatch.setattr(isolated_tools, "wrap_isolated_tool", slow_wrap)
    registry = _registry(tmp_path, tools_file, _resources(tools_file))

    def first_call(_: int) -> Any:
        return registry["refuses"].invoke({"message": "x"})

    def late_call(_: int) -> Any:
        while not dict.__contains__(registry, "refuses"):  # registered, but the first thread is still wrapping it
            time.sleep(0.005)
        return first_call(0)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(first_call, 0)
        late = pool.submit(late_call, 0)
        assert (first.result(), late.result()) == ("from fake", "from fake")


def test_the_worker_gets_the_tool_path_as_the_project_names_it_not_through_a_symlink(
    tmp_path: Path, tools_file: Path, fake: _FakeExecutor
) -> None:
    link = tmp_path / "live"
    link.symlink_to(tools_file.parent)  # a git-sync style link that is repointed on rotation
    registry = ManifestToolRegistry(_resources(tools_file), [], tools_dir=link, packages_dir=tmp_path / "pk")
    registry["refuses"].invoke({"message": "x"})
    assert fake.calls[0].module_file == link / "iso_tools.py"


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
def test_killing_a_group_with_nothing_left_in_it_is_not_an_error(monkeypatch: pytest.MonkeyPatch, error: type) -> None:
    def killpg(pgid: int, sig: int) -> None:
        raise error

    monkeypatch.setattr(tool_executors.os, "killpg", killpg)
    tool_executors._kill_group(SimpleNamespace(pid=123))  # type: ignore[arg-type]  # only `.pid` is read


def test_a_worker_whose_host_is_killed_exits(tmp_path: Path) -> None:
    import subprocess

    tool_file = tmp_path / "napper.py"
    tool_file.write_text(
        "import os, time\n"
        "from langchain_core.tools import tool\n\n"
        "@tool\n"
        "def napper(pid_file: str) -> str:\n"
        '    """Report its pid, then sleep."""\n'
        "    open(pid_file, 'w').write(str(os.getpid()))\n"
        "    time.sleep(60)\n"
        "    return 'late'\n"
    )
    pid_file = tmp_path / "pid"
    host_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from abt.contracts.tools import IsolatedToolCall\n"
        "from abt.packages import tool_executors as te\n"
        "call = IsolatedToolCall(module_file=Path(sys.argv[1]), tool_name='napper', arguments={'pid_file': sys.argv[2]})\n"
        "te.run_worker_command([sys.executable, '-I', str(te._WORKER)], {'PATH': '/usr/bin:/bin'}, call)\n"
    )
    host = subprocess.Popen([sys.executable, "-c", host_script, str(tool_file), str(pid_file)])
    worker_pid = 0
    try:
        deadline = time.monotonic() + 15
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "the worker never started"
            time.sleep(0.05)
        worker_pid = int(pid_file.read_text())
        host.kill()  # no cleanup runs, as with SIGKILL or an OOM kill
        host.wait()
        assert _wait_until_gone(worker_pid), "the worker outlived its host"
    finally:
        if worker_pid:
            with contextlib.suppress(ProcessLookupError):
                os.kill(worker_pid, 9)


def _scratch(root: Path, name: str, *, age: float) -> Path:
    directory = root / f"abt-isolated-{name}"
    directory.mkdir()
    (directory / ".lock").touch()
    old = time.time() - age
    os.utime(directory, (old, old))
    return directory


def test_a_new_run_sweeps_directories_left_by_runs_that_died(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    abandoned = _scratch(tmp_path, "dead", age=3600)
    young = _scratch(tmp_path, "young", age=1)  # its owner may not have locked it yet
    alive = _scratch(tmp_path, "alive", age=3600)
    other = tmp_path / "unrelated"
    other.mkdir()
    holder = os.open(alive / ".lock", os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    scope = IsolatedRunScope()
    try:
        scope.directory()
        assert not abandoned.exists()
        assert young.exists() and alive.exists() and other.exists()
    finally:
        scope.close()
        os.close(holder)


def test_a_run_killed_with_sigkill_is_cleaned_up_by_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(contracts_tools, "_SWEEP_MIN_AGE_SECONDS", 0.0)
    doomed = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time\n"
            "from abt.contracts.tools import IsolatedRunScope\n"
            "print(IsolatedRunScope().directory(), flush=True)\n"
            "time.sleep(60)\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "TMPDIR": str(tmp_path)},
    )
    try:
        assert doomed.stdout is not None
        leftover = Path(doomed.stdout.readline().strip())
        assert leftover.is_dir()
        doomed.kill()  # no finally, no atexit: only the kernel releases its lock
        doomed.wait()
        assert leftover.is_dir()
        scope = IsolatedRunScope()
        try:
            scope.directory()
            assert not leftover.exists()
        finally:
            scope.close()
    finally:
        doomed.kill()


def test_a_stalled_command_is_killed_at_the_timeout(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        tool_executors.spawn_and_collect(
            ["sh", "-c", f"sleep 302 >/dev/null 2>&1 </dev/null & echo $! > {marker}; sleep 60"],
            dict(os.environ),
            b"",
            max_output=1024,
            scope=None,
            timeout=0.5,
        )
    pid = marker.read_text().strip()
    try:
        assert _wait_until_gone(pid), "a descendant of the stalled command outlived the timeout"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid), 9)
    assert time.monotonic() - started < 10


def test_a_stalled_uv_step_fails_the_build_with_a_clear_error(
    with_uv: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sleeper = tmp_path / "uv"
    sleeper.write_text("#!/bin/sh\nexec sleep 60\n")
    sleeper.chmod(0o755)
    monkeypatch.setattr(tool_executors, "_uv", lambda: str(sleeper))
    monkeypatch.setattr(tool_executors, "_UV_STEP_TIMEOUT_SECONDS", 0.5)
    env_dir = tmp_path / "env"

    with pytest.raises(IsolatedToolError, match=r"`uv venv` did not finish in .* and was stopped"):
        UvExecutor()._build(_iso(), env_dir, None)
    assert not env_dir.exists()
