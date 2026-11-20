"""Unit tests for :mod:`abt.integrations._subprocess_env`."""

from __future__ import annotations

import base64
import http.server
import shutil
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from abt.adapters.github.client import get_github_token
from abt.integrations._subprocess_env import _GIT_CONFIG_OVERRIDES, blocked_transport_message, git_gh_subprocess_env


def test_no_interactive_pager_or_editor() -> None:
    """Pager/editor must be neutralized so unattended git/gh subprocesses never hang."""
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="rg")

    assert env["GIT_PAGER"] == "cat"
    assert env["PAGER"] == "cat"
    assert env["GIT_EDITOR"] == "true"


def test_non_interactive_prompt_still_disabled() -> None:
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="git")

    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_LFS_SKIP_SMUDGE"] == "1"


_TOKEN = "fake-credential-0123456789"
_HEADER_KEY = "http.https://github.com/.extraheader"


def _env_for(
    program: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile_token: str | None = _TOKEN,
    args: tuple[str, ...] = ("fetch",),
) -> dict[str, str]:
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT"):
        monkeypatch.delenv(var, raising=False)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=profile_token):
        return git_gh_subprocess_env(program=program, args=args)


def _config(env: dict[str, str]) -> list[tuple[str, str]]:
    """The ``GIT_CONFIG_*`` entries git will read, in order."""
    return [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env.get("GIT_CONFIG_COUNT", 0)))
    ]


def _headers(env: dict[str, str]) -> list[str]:
    return [value for key, value in _config(env) if key == _HEADER_KEY]


def _extraheader(env: dict[str, str]) -> str:
    (header,) = _headers(env)
    return header


def test_git_gets_a_github_scoped_header_and_no_token_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env_for("git", monkeypatch)

    header = _extraheader(env)
    assert header == "Authorization: Basic " + base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
    assert not [k for k, v in env.items() if _TOKEN in v]


def test_gh_keeps_token_variables_and_gets_no_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env_for("gh", monkeypatch)

    assert env["GH_TOKEN"] == env["GITHUB_TOKEN"] == _TOKEN
    assert "GIT_CONFIG_COUNT" not in env


@pytest.mark.parametrize("program", ["rg", "cat", "grep"])
def test_other_programs_get_no_token_even_one_inherited_from_the_environment(
    program: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", _TOKEN)
    monkeypatch.setenv("GH_TOKEN", _TOKEN)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=_TOKEN):
        env = git_gh_subprocess_env(program=program, args=["fetch"])

    assert not [k for k, v in env.items() if _TOKEN in v]
    assert "GIT_CONFIG_COUNT" not in env


def _git_header_token(env: dict[str, str]) -> str:
    encoded = _extraheader(env).removeprefix("Authorization: Basic ")
    return base64.b64decode(encoded).decode().removeprefix("x-access-token:")


def _resolve_everywhere(
    monkeypatch: pytest.MonkeyPatch, *, profile: str, github_token: str | None, gh_token: str | None
) -> tuple[str, str, str]:
    """The token REST callers, the git header and the gh environment each resolve, through the real resolver."""
    for var, value in (("GITHUB_TOKEN", github_token), ("GH_TOKEN", gh_token)):
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    with patch("abt.adapters.github.client._github_token_from_profile", return_value=profile):
        rest = get_github_token()
        git_env = git_gh_subprocess_env(program="git", args=["fetch"])
        gh_env = git_gh_subprocess_env(program="gh", args=["pr", "list"])
    assert gh_env["GH_TOKEN"] == gh_env["GITHUB_TOKEN"]
    return rest, _git_header_token(git_env), gh_env["GH_TOKEN"]


def test_profile_token_wins_over_env_for_rest_git_and_gh_alike(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = _resolve_everywhere(monkeypatch, profile="from-profile", github_token="from-env", gh_token=None)

    assert resolved == ("from-profile",) * 3


@pytest.mark.parametrize(
    ("github_token", "gh_token", "expected"),
    [
        ("from-github-token", "from-gh-token", "from-github-token"),
        (None, "from-gh-token", "from-gh-token"),
        ("  ", "from-gh-token", "from-gh-token"),
    ],
)
def test_without_a_profile_token_env_resolves_the_same_everywhere(
    github_token: str | None, gh_token: str | None, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolved = _resolve_everywhere(monkeypatch, profile="", github_token=github_token, gh_token=gh_token)

    assert resolved == (expected,) * 3


@pytest.mark.parametrize(
    ("args", "carries_header"),
    [
        (["clone", "--bare", "--", "https://github.com/o/r.git"], True),
        (["fetch", "--deepen=5", "origin", "main"], True),
        (["-C", "dir", "pull"], True),
        (["push", "origin"], True),
        (["ls-remote", "--symref", "--", "https://github.com/o/r.git", "HEAD"], True),
        (["lfs", "pull"], True),
        (["submodule", "update", "--init"], True),
        (["remote", "update"], True),
        (["rev-parse", "--verify", "main"], False),
        (["worktree", "prune"], False),
        (["worktree", "add", "--detach", "dir", "origin/main"], False),
        (["sparse-checkout", "set", "--", "a"], False),
        (["log", "-3"], False),
        (["diff", "HEAD~1"], False),
        (["grep", "-n", "fetch"], False),
        (["for-each-ref", "refs/heads"], False),
        (["status"], False),
        (["submodule", "status"], False),
        (["remote", "-v"], False),
        ([], False),
    ],
)
def test_git_carries_the_header_only_for_network_subcommands(
    args: list[str], carries_header: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _env_for("git", monkeypatch, args=tuple(args))

    assert bool(_headers(env)) is carries_header
    assert not [v for k, v in env.items() if _TOKEN in v and not k.startswith("GIT_CONFIG_VALUE")]
    if not carries_header:
        assert not [v for v in env.values() if base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode() in v]


def test_program_is_required() -> None:
    with pytest.raises(TypeError):
        git_gh_subprocess_env()  # type: ignore[call-arg]  # asserting the signature: a caller must say what it runs


@pytest.mark.parametrize("count", ["-1", "-5", "abc", "", "1.5"])
def test_bad_git_config_count_is_treated_as_zero(count: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", count)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=_TOKEN):
        env = git_gh_subprocess_env(program="git", args=["fetch"])

    assert env["GIT_CONFIG_COUNT"] == str(len(_GIT_CONFIG_OVERRIDES) + 1)
    assert _config(env)[-1][0] == _HEADER_KEY
    assert "GIT_CONFIG_KEY_-1" not in env


def test_git_without_a_token_adds_no_header(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env_for("git", monkeypatch, profile_token=None)

    assert not _headers(env)
    assert _config(env) == list(_GIT_CONFIG_OVERRIDES)


def test_git_header_is_appended_after_existing_env_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=_TOKEN):
        env = git_gh_subprocess_env(program="git", args=["fetch"])

    entries = _config(env)
    assert entries[0] == ("core.abbrev", "12")
    assert entries[-1][0] == _HEADER_KEY
    assert len(entries) == len(_GIT_CONFIG_OVERRIDES) + 2


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize(
    ("url", "attached"),
    [
        ("https://github.com/org/repo.git", True),
        ("http://github.com/org/repo.git", False),
        ("https://github.com.evil.test/org/repo.git", False),
        ("https://evilgithub.com/org/repo.git", False),
        ("https://github.com@evil.test/org/repo.git", False),
        ("https://gitlab.example.test/org/repo.git", False),
        ("git@github.com:org/repo.git", False),
    ],
)
def test_real_git_attaches_the_header_to_github_https_only(
    url: str, attached: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = _env_for("git", monkeypatch)
    env["GIT_CONFIG_GLOBAL"] = str(tmp_path / "empty")
    env["GIT_CONFIG_NOSYSTEM"] = "1"

    result = subprocess.run(
        ["git", "config", "--get-urlmatch", "http.extraheader", url], env=env, capture_output=True, text=True
    )

    assert (result.stdout.strip() == _extraheader(env)) is attached


def test_children_do_not_inherit_unrelated_host_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "DATABRICKS_TOKEN", "SLACK_BOT_TOKEN"):
        monkeypatch.setenv(name, "sentinel")
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="git")

    assert not {"ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "DATABRICKS_TOKEN", "SLACK_BOT_TOKEN"} & env.keys()


def test_children_keep_what_they_need_to_run_and_reach_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    kept = {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "LANG": "C.UTF-8",
        "LC_CTYPE": "C.UTF-8",
        "TERM": "xterm",
        "TMPDIR": "/tmp",
        "HTTPS_PROXY": "http://proxy.invalid:3128",
        "SSL_CERT_FILE": "/etc/ca.pem",
        "REQUESTS_CA_BUNDLE": "/etc/ca.pem",
        "GIT_AUTHOR_NAME": "A",
        "GIT_SSH_COMMAND": "ssh -i k",
    }
    for name, value in kept.items():
        monkeypatch.setenv(name, value)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="git")

    assert {name: env[name] for name in kept} == kept


def test_non_secret_pointers_git_and_gh_need_are_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    pointers = {
        "GH_HOST": "ghe.example.com",
        "GH_PROMPT_DISABLED": "1",
        "GNUPGHOME": "/home/u/.gnupg",
        "GPG_TTY": "/dev/ttys001",
        "SSH_ASKPASS": "/usr/bin/askpass",
        "KRB5CCNAME": "FILE:/tmp/krb5cc_1000",
        "LD_LIBRARY_PATH": "/opt/lib",
    }
    for name, value in pointers.items():
        monkeypatch.setenv(name, value)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="gh")

    assert {name: env[name] for name in pointers} == pointers


def test_a_variable_outside_the_list_reaches_children_only_when_named_in_the_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "sentinel")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "sentinel")
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        assert "GH_ENTERPRISE_TOKEN" not in git_gh_subprocess_env(program="gh")

        monkeypatch.setenv("ABT_TOOL_ENV_PASSTHROUGH", " GH_ENTERPRISE_TOKEN , ,MISSING_VAR")
        env = git_gh_subprocess_env(program="gh")

    assert env["GH_ENTERPRISE_TOKEN"] == "sentinel"
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "MISSING_VAR" not in env


def test_git_variables_that_name_a_repository_or_hold_a_token_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Launched from a git hook, abt has GIT_DIR and GIT_INDEX_FILE set: its tools must not read that repository."""
    dropped = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_TOKEN", "GIT_PASSWORD", "GIT_ACCESS_TOKEN")
    for name in dropped:
        monkeypatch.setenv(name, "sentinel")
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="git")

    assert not set(dropped) & env.keys()


def test_the_git_variables_a_working_setup_needs_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    kept = {
        "GIT_SSH": "/usr/bin/ssh",
        "GIT_ASKPASS": "/usr/bin/askpass",
        "GIT_SSL_CAINFO": "/etc/ca.pem",
        "GIT_ALLOW_PROTOCOL": "https:ssh",
        "GIT_HTTP_LOW_SPEED_LIMIT": "1000",
        "GIT_COMMITTER_EMAIL": "a@example.com",
        "GIT_CONFIG_GLOBAL": "/home/u/.gitconfig",
    }
    for name, value in kept.items():
        monkeypatch.setenv(name, value)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="git")

    assert {name: env[name] for name in kept} == kept


def test_keyring_agent_and_windows_location_variables_are_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    pointers = (
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "SSH_AGENT_PID",
        "ALLUSERSPROFILE",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
    )
    for name in pointers:
        monkeypatch.setenv(name, "value")
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        env = git_gh_subprocess_env(program="gh")

    assert set(pointers) <= env.keys()


def test_isolated_workers_and_cli_tools_share_one_base_list_and_one_capture_limit() -> None:
    from abt.infra import subprocess_policy
    from abt.packages import cli_runner, tool_executors

    assert tool_executors.BASE_ENV is subprocess_policy.BASE_ENV
    assert cli_runner.MAX_CAPTURE_BYTES == tool_executors.MAX_CAPTURE_BYTES == subprocess_policy.MAX_CAPTURE_BYTES


@pytest.mark.parametrize("args", [["clone"], ["fetch"], ["push"], ["ls-remote"]])
def test_network_git_only_speaks_https_by_default(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """An ``insteadOf`` rewrite or a redirect must not turn a clone into a ``file://`` or ssh transfer."""
    monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        assert git_gh_subprocess_env(program="git", args=args)["GIT_ALLOW_PROTOCOL"] == "https"


def test_an_operators_git_allow_protocol_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "https:file")
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        assert git_gh_subprocess_env(program="git", args=["clone"])["GIT_ALLOW_PROTOCOL"] == "https:file"


def test_local_git_calls_do_not_get_a_protocol_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
    with patch("abt.integrations._subprocess_env.get_github_token", return_value=None):
        assert "GIT_ALLOW_PROTOCOL" not in git_gh_subprocess_env(program="git", args=["log"])


def test_a_blocked_transport_is_explained_with_the_override() -> None:
    message = blocked_transport_message("fatal: transport 'ssh' not allowed\n")

    assert message is not None
    assert "\n" not in message
    assert "GIT_ALLOW_PROTOCOL=https:ssh" in message
    assert "insteadOf" in message


def test_other_git_errors_are_not_rewritten() -> None:
    assert blocked_transport_message("fatal: repository 'https://h/a/b/' not found") is None


class _Counting(http.server.BaseHTTPRequestHandler):
    hits: list[str]
    redirect_to: str | None = None

    def do_GET(self) -> None:
        self.hits.append(self.path)
        if self.redirect_to:
            self.send_response(302)
            # A fixed target: nothing from the request goes into a header.
            self.send_header("Location", f"{self.redirect_to}/o/r.git/info/refs?service=git-upload-pack")
        else:
            self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def redirecting_servers():
    """``public`` answers every request with a redirect to ``internal``; each records what it was asked."""
    servers: list[http.server.HTTPServer] = []

    def start(redirect_to: str | None) -> tuple[http.server.HTTPServer, list[str]]:
        hits: list[str] = []
        handler = type("Handler", (_Counting,), {"hits": hits, "redirect_to": redirect_to})
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server, hits

    internal, internal_hits = start(None)
    public, _ = start(f"http://127.0.0.1:{internal.server_port}")
    yield f"http://127.0.0.1:{public.server_port}/o/r.git", internal_hits
    for server in servers:
        server.shutdown()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_a_redirect_from_a_public_url_to_an_internal_address_is_not_followed(
    redirecting_servers, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """git follows a redirect on the first request by default, which would let a public URL reach 169.254.x.x."""
    url, internal_hits = redirecting_servers
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "http")  # the servers here are plain http
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty"))
    env = _env_for("git", monkeypatch, profile_token=None, args=("ls-remote",))
    env["GIT_ALLOW_PROTOCOL"] = "http"

    control = {**env, "GIT_CONFIG_COUNT": "0"}
    subprocess.run(["git", "ls-remote", url], env=control, capture_output=True, text=True, timeout=30)
    assert internal_hits, "the control did not follow the redirect, so this test proves nothing"
    internal_hits.clear()

    result = subprocess.run(["git", "ls-remote", url], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode != 0
    assert internal_hits == []


@pytest.mark.parametrize(
    "var", ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"]
)
def test_git_does_not_inherit_variables_that_point_it_at_another_repository(
    var: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool validates the clone's path, then git must run in that clone, not wherever abt's own env points."""
    monkeypatch.setenv(var, "/somewhere/else")

    assert var not in _env_for("git", monkeypatch, args=("status",))
    assert var not in _env_for("rg", monkeypatch, args=("x",))  # outside the allow-listed environment too


def test_an_inherited_git_dir_does_not_redirect_a_tool_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    other = tmp_path / "other"
    for repo in (clone, other):
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    env = _env_for("git", monkeypatch, profile_token=None, args=("rev-parse",))

    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=clone, env=env, capture_output=True, text=True, check=True
    ).stdout.strip()

    assert Path(top).resolve() == clone.resolve()
