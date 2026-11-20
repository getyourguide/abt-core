from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest

from abt.cli.compile import _compile_command
from abt.cli.docs import _docs_generate, _docs_serve

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


@pytest.fixture(autouse=True)
def _clear_workspace_env(monkeypatch):
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def _write_profiles(root: Path) -> None:
    (root / "profiles.yaml").write_text(
        "default:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      type: bedrock\n"
        "      model_id: eu.anthropic.claude-sonnet-4-20250514-v1:0\n"
        "      region: eu-central-1\n"
    )


def test_docs_generate_command(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _docs_generate(str(tmp_path), None, target=None, profiles_dir=None)
    assert rc == 0
    assert (tmp_path / "target" / "docs" / "index.html").is_file()


def _demo_project(root: Path) -> None:
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (root / "abt.yaml").write_text("profile: default\n")
    _write_profiles(root)


def test_docs_generate_prints_index_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _demo_project(tmp_path)
    assert _docs_generate(str(tmp_path), None, target=None, profiles_dir=None) == 0
    out = capsys.readouterr().out
    assert f"Docs written to: {tmp_path / 'target' / 'docs' / 'index.html'}" in out


def test_docs_generate_quiet_prints_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _demo_project(tmp_path)
    assert _docs_generate(str(tmp_path), None, target=None, profiles_dir=None, quiet=True) == 0
    assert capsys.readouterr().out == ""
    assert (tmp_path / "target" / "docs" / "index.html").is_file()


def test_docs_generate_stateless_rejects_blank_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    monkeypatch.setenv("ABT_STATELESS", "1")

    rc = _docs_generate(str(tmp_path), "   ", target=None, profiles_dir=None)
    assert rc == 1
    err = capsys.readouterr().err
    assert "Cannot generate docs with stateless mode and no explicit --out path." in err


def test_docs_generate_includes_python_tools_on_mcps_tab(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "tools" / "widgets.py").write_text(
        "from langchain_core.tools import tool\n\n"
        "@tool\n"
        "def widget_ping() -> str:\n"
        '    """Pings the widget subsystem."""\n'
        '    return "pong"\n',
        encoding="utf-8",
    )
    (tmp_path / "agents" / "demo.md").write_text(
        "---\nname: demo\ndescription: Demo\ntools:\n  - widget_ping\n---\n\nSystem prompt\n",
        encoding="utf-8",
    )
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    _write_profiles(tmp_path)

    rc = _docs_generate(str(tmp_path), None, target=None, profiles_dir=None)
    assert rc == 0
    html = (tmp_path / "target" / "docs" / "index.html").read_text(encoding="utf-8")
    assert "widget_ping" in html
    assert "Project tools" in html
    assert "Python tools (" in html


def test_docs_generate_includes_hop_selector_search_support(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _docs_generate(str(tmp_path), None, target=None, profiles_dir=None)
    assert rc == 0
    html = (tmp_path / "target" / "docs" / "index.html").read_text()
    # Bundled/minified JS keeps some graph-filter identifiers as strings on window.
    assert "graph-search-input" in html
    assert "applyCombinedGraphFilter" in html
    assert "window.applyHashRoute" in html or "applyHashRoute" in html
    assert ">MCPs</button>" in html or ">Tools</button>" in html
    assert "Available tools (" in html
    assert "Used by subagents" not in html
    assert 'details class="mcp-tools-dropdown"' in html
    assert 'class="mcp-tools-dropdown" open' not in html


def test_compile_command_success(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None)
    assert rc == 0
    assert (tmp_path / "target" / "manifest.json").is_file()
    assert not (tmp_path / "target" / "docs" / "index.html").exists()


def test_compile_no_manifest_skips_manifest_and_compiled_dir(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None, no_manifest=True)
    assert rc == 0
    assert not (tmp_path / "target" / "manifest.json").exists()
    assert not (tmp_path / "target" / "compiled").exists()


def test_compile_command_success_prints_summary_only(tmp_path: Path, capsys) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\ntags:\n  - ship\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Compiled 1 agent(s)." in out
    assert "Manifest written to:" in out
    assert "file(s) to:" in out and "agents: 1" in out
    assert "demo" not in out


def test_compile_command_duplicate_name_fails(tmp_path: Path) -> None:
    (tmp_path / "agents" / "a").mkdir(parents=True)
    (tmp_path / "agents" / "b").mkdir(parents=True)
    (tmp_path / "agents" / "a" / "shared.md").write_text("---\ndescription: A\n---\n\nA\n")
    (tmp_path / "agents" / "b" / "shared.md").write_text("---\ndescription: B\n---\n\nB\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None)
    assert rc == 2


def test_compile_command_fails_on_missing_mcp_env_var(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "mcps" / "github.json").write_text(
        '{"type":"http","url":"https://example.com/mcp",'
        '"headers":{"Authorization":"Bearer {{ env_var(\'MISSING_TOKEN\') }}"}}'
    )
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    monkeypatch.delenv("MISSING_TOKEN", raising=False)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None, live=True)
    assert rc == 1


# ---------------------------------------------------------------------------
# Artifact path placement regression tests
# ---------------------------------------------------------------------------


def test_compile_writes_manifest_under_artifacts(tmp_path: Path) -> None:
    """manifest.json must end up at <workspace>/target/manifest.json."""
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None)
    assert rc == 0
    manifest = tmp_path / "target" / "manifest.json"
    assert manifest.is_file()
    assert "target/workspace" not in str(manifest)
    compiled_agent = tmp_path / "target" / "compiled" / tmp_path.name / "agents" / "demo.md"
    assert compiled_agent.is_file()


def test_compile_manifest_not_under_old_nested_path(tmp_path: Path) -> None:
    """Regression: manifest must NOT be at target/workspace/manifest.json."""
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    _compile_command(str(tmp_path), target=None, profiles_dir=None)
    assert not (tmp_path / "target" / "workspace" / "manifest.json").exists()


def test_docs_generate_outputs_under_artifacts_docs(tmp_path: Path) -> None:
    """Docs must be at <workspace>/target/docs/index.html."""
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _docs_generate(str(tmp_path), None, target=None, profiles_dir=None)
    assert rc == 0
    index = tmp_path / "target" / "docs" / "index.html"
    assert index.is_file()
    assert "target/workspace" not in str(index)


def test_docs_generate_not_under_old_nested_path(tmp_path: Path) -> None:
    """Regression: docs must NOT be at target/workspace/docs/."""
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "tools").mkdir(parents=True)
    (tmp_path / "mcps").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    _docs_generate(str(tmp_path), None, target=None, profiles_dir=None)
    assert not (tmp_path / "target" / "workspace" / "docs").exists()


def test_docs_serve_port_in_use_prints_styled_error_no_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    (tmp_path / "target" / "docs").mkdir(parents=True)
    (tmp_path / "target" / "docs" / "index.html").write_text("<html></html>")

    def _boom_run(coro):
        coro.close()
        raise OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))

    monkeypatch.setattr("abt.cli.docs.asyncio.run", _boom_run)
    assert _docs_serve(str(tmp_path), 7777, target=None, profiles_dir=None) == 1
    err = capsys.readouterr().err
    assert "ERROR:" in err
    assert "7777" in err
    assert "Traceback" not in err


@pytest.mark.parametrize(("host", "warns"), [("127.0.0.1", False), ("localhost", False), ("10.0.0.5", True)])
def test_docs_serve_warns_only_when_listening_beyond_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], host: str, warns: bool
) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    (tmp_path / "target" / "docs").mkdir(parents=True)
    (tmp_path / "target" / "docs" / "index.html").write_text("<html></html>")
    monkeypatch.setattr("abt.cli.docs.asyncio.run", lambda coro: coro.close())

    assert _docs_serve(str(tmp_path), 7777, host=host, target=None, profiles_dir=None) == 0

    assert ("no authentication" in capsys.readouterr().err) is warns


@pytest.mark.parametrize(
    ("stamp", "warns"),
    [("current", False), ("0123456789", True), (None, True)],
    ids=["current-build", "other-build", "unstamped-page"],
)
def test_docs_serve_warns_when_generated_page_is_from_another_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stamp: str | None,
    warns: bool,
) -> None:
    from abt.site import docs_build_id

    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    (tmp_path / "target" / "docs").mkdir(parents=True)
    build = docs_build_id() if stamp == "current" else stamp
    meta = f'<meta name="abt-docs-build" content="{build}">' if build else ""
    (tmp_path / "target" / "docs" / "index.html").write_text(f"<html><head>{meta}</head></html>")
    monkeypatch.setattr("abt.cli.docs.asyncio.run", lambda coro: coro.close())

    assert _docs_serve(str(tmp_path), 7777, target=None, profiles_dir=None) == 0

    err = capsys.readouterr().err
    assert ("abt docs generate" in err) is warns


def test_docs_serve_still_starts_when_the_build_stamp_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    (tmp_path / "target" / "docs").mkdir(parents=True)
    (tmp_path / "target" / "docs" / "index.html").write_text("<html></html>")

    def _locked(_path: Path) -> str | None:
        raise PermissionError("locked")

    monkeypatch.setattr("abt.site.read_docs_build_id", _locked)
    monkeypatch.setattr("abt.cli.docs.asyncio.run", lambda coro: coro.close())

    assert _docs_serve(str(tmp_path), 7777, target=None, profiles_dir=None) == 0
    assert "Traceback" not in capsys.readouterr().err


def test_compile_with_workspace_override_places_artifacts_correctly(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """When AGENT_WORKSPACE_DIR is set, artifacts go under that workspace."""
    ws = tmp_path / "my_workspace"
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(ws))
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nPrompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None)
    assert rc == 0
    assert (ws / "target" / "manifest.json").is_file()
    assert not (tmp_path / "target" / "manifest.json").exists()
    assert (ws / "target" / "compiled" / tmp_path.name / "agents" / "demo.md").is_file()


def test_docs_serve_missing_extra_hint_is_installable(tmp_path: Path, monkeypatch, capsys) -> None:
    # The serve extra is not on PyPI yet, so the hint must name an install command that works today.
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "demo.md").write_text("---\nname: demo\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    assert _docs_generate(str(tmp_path), None, target=None, profiles_dir=None) == 0
    monkeypatch.setitem(sys.modules, "abt.serve", None)

    rc = _docs_serve(str(tmp_path), 8080, target=None, profiles_dir=None)

    captured = capsys.readouterr()
    assert rc == 1
    assert "git+https://github.com/getyourguide/abt-core.git" in captured.out + captured.err


def test_docs_generate_quiet_suppresses_stateless_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _demo_project(tmp_path)
    monkeypatch.setenv("ABT_STATELESS", "1")
    out_path = str(tmp_path / "out" / "index.html")

    assert _docs_generate(str(tmp_path), out_path, target=None, profiles_dir=None) == 0
    assert "Stateless mode is active" in capsys.readouterr().err

    assert _docs_generate(str(tmp_path), out_path, target=None, profiles_dir=None, quiet=True) == 0
    captured = capsys.readouterr()
    assert "Stateless mode is active" not in captured.err
    assert captured.out == ""


# ---------------------------------------------------------------------------
# Secrets never reach the shareable build artifacts (manifest, compiled/, docs HTML, partial-parse cache)
# ---------------------------------------------------------------------------

_CANARY = "canary-3f9a7c1e-not-a-real-secret"


def _files_containing(root: Path, needle: str) -> list[str]:
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() and needle.encode() in p.read_bytes()
    )


@pytest.mark.parametrize(
    ("relpath", "text"),
    [
        ("agents/leaky.md", "---\ndescription: d\n---\n\nKey is {{ env_var('ABT_TEST_CANARY') }}\n"),
        ("prompts/leaky.md", "Key is {{ env_var('ABT_TEST_CANARY') }}\n"),
        ("context/leaky.md", "Key is {{ env_var('ABT_TEST_CANARY') }}\n"),
    ],
)
def test_compile_rejects_env_var_in_a_prompt_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], relpath: str, text: str
) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nSystem prompt\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    (tmp_path / relpath).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / relpath).write_text(text)
    monkeypatch.setenv("ABT_TEST_CANARY", _CANARY)

    rc = _compile_command(str(tmp_path), target=None, profiles_dir=None)

    out = capsys.readouterr()
    assert rc == 2
    assert "env_var('ABT_TEST_CANARY') is not allowed" in out.err + out.out
    assert _CANARY not in out.err + out.out
    assert _files_containing(tmp_path, _CANARY) == []


def test_env_var_in_an_agent_body_has_the_same_error_code_as_in_prompts(tmp_path: Path) -> None:
    from abt.artifacts import compile_manifest
    from abt.exceptions import CompilationError

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\n\nKey {{ env_var('HOME') }}\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    with pytest.raises(CompilationError) as exc_info:
        compile_manifest(tmp_path, use_partial_parse=False)
    assert exc_info.value.code == "E_ENV_VAR_TEMPLATE"


def test_compile_and_docs_keep_env_var_values_out_of_artifacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\ntools: [gh__search]\n---\n\nSystem prompt\n")
    (tmp_path / "mcps").mkdir()
    (tmp_path / "mcps" / "gh.json").write_text(
        '{"type":"http","url":"https://example.invalid/mcp",'
        '"headers":{"Authorization":"Bearer {{ env_var(\'ABT_TEST_CANARY\') }}"}}'
    )
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "thread.yaml").write_text(
        "name: thread\ntype: slack_thread\nconfig:\n  token: \"{{ env_var('ABT_TEST_CANARY') }}\"\n"
    )
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    monkeypatch.setenv("ABT_TEST_CANARY", _CANARY)

    assert _compile_command(str(tmp_path), target=None, profiles_dir=None) == 0
    assert _docs_generate(str(tmp_path), None, target=None, profiles_dir=None) == 0

    assert (tmp_path / "target" / "docs" / "index.html").is_file()
    assert _files_containing(tmp_path / "target", _CANARY) == []


def test_docs_serve_reports_a_port_that_is_taken_instead_of_exiting_with_uvicorns_code_3(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """uvicorn exits the process (code 3) on a failed bind; the probe turns it into the usual port-in-use error."""
    import socket

    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)
    (tmp_path / "target" / "docs").mkdir(parents=True)
    (tmp_path / "target" / "docs" / "index.html").write_text("<html></html>")

    with socket.socket() as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        assert _docs_serve(str(tmp_path), port, target=None, profiles_dir=None) == 1

    err = capsys.readouterr().err
    assert f"Port {port} is already in use" in err
    assert "Traceback" not in err


def test_probe_bind_reports_a_port_in_use_and_ignores_other_bind_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    from abt.serve.routes import _probe_bind

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises(OSError) as exc_info:
            _probe_bind("127.0.0.1", taken.getsockname()[1])
        assert exc_info.value.errno == errno.EADDRINUSE

    def _no_such_address(self: socket.socket, address: object) -> None:
        raise OSError(errno.EADDRNOTAVAIL, os.strerror(errno.EADDRNOTAVAIL))

    monkeypatch.setattr(socket.socket, "bind", _no_such_address)
    _probe_bind("127.0.0.1", 0)
