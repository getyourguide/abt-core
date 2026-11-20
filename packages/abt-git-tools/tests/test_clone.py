"""Tests for the clone tool."""

from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_repos_root(tmp_path: Path) -> Path:
    repos_root = tmp_path / "target" / "repos"
    repos_root.mkdir(parents=True)
    return repos_root


def _make_fake_repo(repos_root: Path, name: str) -> Path:
    repo_dir = repos_root / name
    repo_dir.mkdir(parents=True)
    (repo_dir / ".git").mkdir()
    return repo_dir


# ---------------------------------------------------------------------------
# _url_to_repo_name
# ---------------------------------------------------------------------------


def test_url_to_repo_name_owner_name() -> None:
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name("acme/my-repo") == "acme___my-repo"


def test_url_to_repo_name_strips_git_suffix() -> None:
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name("acme/my-repo.git") == "acme___my-repo"


def test_url_to_repo_name_https_url() -> None:
    from tools.repo_clone import _url_to_repo_name

    name = _url_to_repo_name("https://github.com/acme/data-pipelines.git")
    assert name == "acme___data-pipelines"


def test_url_to_repo_name_tells_hosts_apart() -> None:
    """The name keys the clone cache: the same owner/name on two hosts must not share a directory."""
    from tools.repo_clone import _url_to_repo_name

    github = _url_to_repo_name("acme/proj")
    assert _url_to_repo_name("https://github.com/acme/proj") == github == "acme___proj"
    a = _url_to_repo_name("https://a.example/acme/proj")
    b = _url_to_repo_name("https://b.example/acme/proj")
    assert len({github, a, b}) == 3
    assert a == "a.example@acme___proj"


def test_url_to_repo_name_keeps_subgroups_and_ports_apart() -> None:
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name("https://git.example/g1/sub/proj.git") != _url_to_repo_name(
        "https://git.example/g2/sub/proj"
    )
    assert _url_to_repo_name("https://git.example:8443/a/b") != _url_to_repo_name("https://git.example/a/b")


def test_a_port_cannot_be_mistaken_for_a_host_suffix() -> None:
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name("https://git.example:8443/acme/proj") != _url_to_repo_name(
        "https://git.example-8443/acme/proj"
    )


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("https://git.example/group_/team/repo", "https://git.example/group/_team/repo"),
        ("https://git.example/g/a_/b", "https://git.example/g/a/_b"),
        ("https://git.example/o/__x", "https://git.example/o_/_x"),
    ],
)
def test_underscores_at_a_segment_edge_cannot_collide_through_the_joiner(a: str, b: str) -> None:
    """``group_`` + ``___`` + ``team`` and ``group`` + ``___`` + ``_team`` are the same string."""
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name(a) != _url_to_repo_name(b)


def test_underscores_inside_a_segment_keep_a_readable_name() -> None:
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name("my_org/my_repo") == "my_org___my_repo"
    assert _url_to_repo_name("https://git.example/a_b/c_d") == "git.example@a_b___c_d"


def test_a_secret_is_not_echoed_when_the_url_is_malformed() -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": "https://user:SECRET@example.com:bad/acme/repo"})

    assert result.startswith("[ERROR]")
    assert "SECRET" not in result
    run.assert_not_called()


def test_a_single_label_host_cannot_take_a_github_shorthand_name() -> None:
    """``https://git/proj`` used to be ``git___proj``, the name of ``git/proj`` on github.com."""
    from tools.repo_clone import _url_to_repo_name

    assert _url_to_repo_name("git/proj") == "git___proj"
    assert _url_to_repo_name("https://git/proj") != _url_to_repo_name("git/proj")
    assert _url_to_repo_name("https://gitlab.com/owner/name") != _url_to_repo_name("owner/name")


def test_the_name_comes_from_the_url_that_is_cloned() -> None:
    from tools.repo_clone import _resolve_clone_url, _url_to_repo_name

    spellings = [
        "https://h.example/a/b",
        "https://H.example/a/b/",
        "https://h.example:443/a//b",
        "https://h.example/a/b.git",
    ]
    assert len({_url_to_repo_name(r) for r in spellings}) == 1
    assert _resolve_clone_url("https://H.example:443/a//b/") == "https://h.example/a/b"
    assert _resolve_clone_url("acme/proj.git") == "https://github.com/acme/proj.git"


@pytest.mark.parametrize(
    "repo",
    [
        "https://" + "h.example/" + "/".join(["segment-" + str(i) * 20 for i in range(1, 9)]),
        "https://h.example/" + "a" * 400,
        "https://github.com/" + "o" * 150 + "/" + "n" * 150,
        "https://h.example/a___b/" + "c" * 300,
    ],
)
def test_generated_names_fit_what_resolve_repo_dir_accepts(repo: str, tmp_path: Path) -> None:
    """A clone that returns a repo_name every other tool then rejects is useless."""
    from abt.packages.tool_exec import MAX_REPO_NAME_BYTES, resolve_repo_dir

    from tools.repo_clone import _url_to_repo_name

    name = _url_to_repo_name(repo)
    assert len(name.encode()) <= MAX_REPO_NAME_BYTES
    assert name == _url_to_repo_name(repo)
    (tmp_path / name / ".git").mkdir(parents=True)
    assert resolve_repo_dir(tmp_path, name) == tmp_path / name
    assert name != _url_to_repo_name(repo + "x")


def test_url_to_repo_name_separator_in_owner_uses_slug_fallback() -> None:
    """If owner contains '___', fall back to full-URL slug to avoid collision."""
    from tools.repo_clone import _url_to_repo_name

    # Contrived edge-case: org name that contains the separator
    name = _url_to_repo_name("https://gitlab.example.com/acme___corp/repo.git")
    # Must NOT be the misleading "acme___corp___repo" form
    assert "acme___corp___repo" not in name
    # Must still be deterministic and filesystem-safe
    assert "/" not in name and len(name) > 0


def test_url_to_repo_name_separator_in_repo_uses_slug_fallback() -> None:
    from tools.repo_clone import _url_to_repo_name

    name = _url_to_repo_name("acme/my___repo")
    assert "acme___my___repo" not in name  # would be ambiguous


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def test_acquire_release_lock(tmp_path: Path) -> None:
    from tools.repo_clone import _acquire_lock, _release_lock

    repos_root = tmp_path / "repos"
    lock = _acquire_lock(repos_root, "testrepo")
    assert lock.is_dir()
    _release_lock(lock)
    assert not lock.exists()


def test_lock_timeout(tmp_path: Path) -> None:
    from tools.repo_clone import _acquire_lock

    repos_root = tmp_path / "repos"
    # Pre-create the lock dir to simulate another process holding it.
    repos_root.mkdir(parents=True)
    lock_dir = repos_root / ".lock-blocker"
    lock_dir.mkdir()
    with pytest.raises(TimeoutError, match="lock"):
        _acquire_lock(repos_root, "blocker", timeout=0.15)


def test_concurrent_clone_different_repos(tmp_path: Path) -> None:
    """Two threads can lock different repos simultaneously without blocking each other."""
    from tools.repo_clone import _acquire_lock, _release_lock

    repos_root = tmp_path / "repos"
    lock_a = _acquire_lock(repos_root, "repo-a")
    lock_b = _acquire_lock(repos_root, "repo-b")
    assert lock_a.is_dir()
    assert lock_b.is_dir()
    _release_lock(lock_a)
    _release_lock(lock_b)


# ---------------------------------------------------------------------------
# _resolve_clone_url
# ---------------------------------------------------------------------------


def test_resolve_clone_url_bare() -> None:
    from tools.repo_clone import _resolve_clone_url

    assert _resolve_clone_url("acme/repo") == "https://github.com/acme/repo.git"


def test_resolve_clone_url_full_url_passthrough() -> None:
    from tools.repo_clone import _resolve_clone_url

    url = "https://gitlab.com/acme/repo.git"
    assert _resolve_clone_url(url) == url


@pytest.mark.parametrize(
    "repo",
    [
        "/etc",
        "/abs/path/to/repo",
        "./relative/repo",
        "../escape",
        "a/b/c",
        "file:///abs/path/to/repo",
        "http://example.com/a/b.git",
        "ssh://git@example.com/a/b.git",
        "git@example.com:a/b.git",
        "ext::sh -c touch% /tmp/x",
        "https://",
        "https://exa mple.com/a/b",
    ],
)
def test_git_clone_refuses_sources_other_than_owner_name_or_https(repo: str) -> None:
    """git would clone a local path or file:// URL, making any repository on the host browsable."""
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": repo})

    assert result.startswith("[ERROR] git_clone accepts owner/name or an https:// URL")
    run.assert_not_called()


@pytest.mark.parametrize("repo", ["acme/widgets\n", "  acme/widgets", "\thttps://github.com/acme/widgets.git "])
def test_git_clone_ignores_whitespace_around_the_source(repo: str) -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run", return_value=(1, "", "stop here")):
        result = git_clone.invoke({"repo": repo})

    assert "accepts owner/name or an https:// URL" not in result
    assert "stop here" in result


@pytest.mark.parametrize("owner", ["/etc", "..", "file:///tmp", "https://evil.example/a"])
def test_git_clone_wildcard_refuses_an_owner_that_is_not_a_plain_name(owner: str) -> None:
    """The owner goes to ``gh repo list``; only a plain owner name may reach it."""
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": f"{owner}/*"})

    assert result.startswith("[ERROR] git_clone owner/* needs a plain owner name")
    run.assert_not_called()


def test_clone_single_checks_the_source_itself() -> None:
    """Every clone, including each entry a wildcard expands to, passes through the same check."""
    from tools.repo_clone import _clone_single

    with patch("tools.repo_clone._run") as run:
        result = _clone_single("/etc/passwd.git", branch="main", depth=1, since=None, sparse_paths=[])

    assert result.startswith("[ERROR] git_clone accepts owner/name or an https:// URL")
    run.assert_not_called()


def test_wildcard_entries_from_gh_are_checked_before_cloning() -> None:
    import json

    from tools.repo_clone import git_clone

    listing = json.dumps([{"nameWithOwner": "acme/ok"}, {"nameWithOwner": "/etc/passwd"}])
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return (0, listing, "") if cmd[0] == "gh" else (1, "", "stop here")

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone.invoke({"repo": "acme/*"})

    assert "accepts owner/name or an https:// URL" in result
    assert not any("/etc/passwd" in " ".join(c) for c in calls)


@pytest.mark.parametrize(
    "repo", ["https://user:tok@example.com/a/b.git", "https://tok@example.com/a/b", "https://:pw@example.com/a/b"]
)
def test_git_clone_refuses_credentials_in_the_url(repo: str) -> None:
    """The userinfo would be stored in the bare cache's config and echoed in errors and directory names."""
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": repo})

    assert result.startswith("[ERROR] git_clone refuses a URL with credentials")
    assert "tok@" not in result and "pw@" not in result and "user:" not in result
    run.assert_not_called()


@pytest.mark.parametrize(
    "repo",
    [
        "ssh://git:SECRET@example.com/a/b.git",
        "http://u:SECRET@example.com/a/b",
        "https://u:SECRET@example.com/a/b",
        "https://u:SE/CRET@example.com/a/b",
        "git@example.com:a/b.git",
        "file:///tmp/SECRET@x",
        "ftp://u:SECRET@example.com/a/b?token=SECRET#SECRET",
        "https://example.com/a/b?token=SECRET",
        "https://example.com/a/b#SECRET",
    ],
)
def test_git_clone_errors_never_echo_credentials_or_query(repo: str) -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": repo})

    assert result.startswith("[ERROR]")
    assert "SECRET" not in result and "CRET" not in result
    run.assert_not_called()


def test_git_clone_error_echo_is_short() -> None:
    from tools.repo_clone import git_clone

    result = git_clone.invoke({"repo": "/" + "x" * 5000})

    assert len(result) < 400


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST.",
        "api.localhost",
        "127.0.0.1",
        "127.1",
        "2130706433",
        "0x7f.0.0.1",
        "0177.0.0.1",
        "0.0.0.1",
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "[::1]",
        "[::ffff:127.0.0.1]",
        "[fe80::1]",
        "[fd00::1]",
    ],
)
def test_git_clone_refuses_internal_hosts(host: str) -> None:
    """A model-chosen URL must not make the machine talk to its own or its network's services."""
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": f"https://{host}/a/b"})

    assert result.startswith("[ERROR]")
    assert "refuses" in result or "accepts owner/name" in result
    run.assert_not_called()


@pytest.mark.parametrize(
    "host",
    [
        "[64:ff9b::7f00:1]",
        "[64:ff9b::a00:1]",
        "[64:ff9b::a9fe:a9fe]",
        "[2002:7f00:1::1]",
        "[::ffff:a00:1]",
        "[::7f00:1]",
    ],
)
def test_git_clone_refuses_ipv6_addresses_that_embed_an_internal_ipv4(host: str) -> None:
    """NAT64, 6to4, IPv4-mapped and IPv4-compatible forms reach the IPv4 address they carry."""
    from tools.repo_clone import _clone_source_error

    assert "refuses" in (_clone_source_error(f"https://{host}/a/b") or "")


def test_git_clone_refuses_ipv6_embedding_a_public_ipv4_only_when_the_prefix_is_not_global() -> None:
    from tools.repo_clone import _is_internal_host

    assert _is_internal_host("64:ff9b::7f00:1")
    assert not _is_internal_host("64:ff9b::808:808")


@pytest.mark.parametrize(
    "repo", ["https://user:ghp_SECRET@host.example/*", "ssh://u:SECRET@host.example/*", "u:SECRET@/*"]
)
def test_wildcard_owner_error_never_echoes_credentials(repo: str) -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": repo})

    assert result.startswith("[ERROR] git_clone owner/* needs a plain owner name")
    assert "SECRET" not in result
    run.assert_not_called()


@pytest.mark.parametrize("host", ["8.8.8.8", "[2001:4860:4860::8888]", "github.com", "gitlab.example.com", "git"])
def test_git_clone_source_check_accepts_public_hosts(host: str) -> None:
    from tools.repo_clone import _clone_source_error

    assert _clone_source_error(f"https://{host}/a/b") is None


@pytest.mark.parametrize(
    "repo", ["https://github.com/a/b?x=1", "https://github.com/a/b#frag", "https://github.com/a/b?"]
)
def test_git_clone_refuses_query_and_fragment(repo: str) -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run") as run:
        result = git_clone.invoke({"repo": repo})

    assert "query string or fragment" in result
    run.assert_not_called()


def test_git_clone_refuses_dot_segments_in_the_path() -> None:
    from tools.repo_clone import _clone_source_error

    assert "'..'" in (_clone_source_error("https://github.com/a/../b") or "")


@pytest.mark.parametrize("repo", ["acme/repo", "https://github.com/acme/repo.git", "https://gitlab.example.com/a/b/c"])
def test_git_clone_source_check_accepts_owner_name_and_https(repo: str) -> None:
    from tools.repo_clone import _clone_source_error

    assert _clone_source_error(repo) is None


# ---------------------------------------------------------------------------
# clone tool (mocked network)
# ---------------------------------------------------------------------------


def _create_worktree_git_marker(cmd: list[str]) -> None:
    """Fake ``git worktree add``'s real-world side effect (a ``.git`` file at the target
    path) so the post-add existence check in ``_create_worktree`` finds what a real
    ``git worktree add`` would have produced."""
    if cmd[:3] == ["git", "worktree", "add"]:
        wt_dir = Path(cmd[5])
        (wt_dir / ".git").mkdir(parents=True, exist_ok=True)


def _fake_run_always_ok(cmd, **_kwargs):
    if len(cmd) >= 3 and cmd[0:2] == ["git", "rev-parse"]:
        return 0, "deadbeef", ""
    if len(cmd) >= 2 and cmd[0:2] == ["git", "ls-files"]:
        return 0, "README.md\n", ""
    if len(cmd) >= 3 and cmd[0:2] == ["git", "checkout"]:
        return 0, "", ""
    if len(cmd) >= 3 and cmd[0:2] == ["git", "ls-remote"]:
        return 0, "ref: refs/heads/main\n", ""
    _create_worktree_git_marker(cmd)
    return 0, "", ""


@patch("abt.infra.io.workspace.get_run_results_dir")
@patch("tools.repo_clone._run", side_effect=_fake_run_always_ok)
def test_clone_repo_new(mock_run: MagicMock, mock_rrd: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    result = git_clone_invoke("acme/my-repo")
    assert "my-repo" in result
    assert "acme___my-repo" in result
    assert "Ready:" in result


# ---------------------------------------------------------------------------
# _shallow_boundary_args / since
# ---------------------------------------------------------------------------


def test_shallow_boundary_args_since_takes_precedence_over_depth() -> None:
    from tools.repo_clone import _shallow_boundary_args

    assert _shallow_boundary_args(1, "7 weeks ago") == ["--shallow-since", "7 weeks ago"]


def test_shallow_boundary_args_depth_when_no_since() -> None:
    from tools.repo_clone import _shallow_boundary_args

    assert _shallow_boundary_args(1, None) == ["--depth", "1"]


def test_shallow_boundary_args_full_history_when_depth_zero_and_no_since() -> None:
    from tools.repo_clone import _shallow_boundary_args

    assert _shallow_boundary_args(0, None) == []


def test_clone_boundary_args_add_single_branch_only_when_bounded() -> None:
    from tools.repo_clone import _clone_boundary_args

    assert _clone_boundary_args(1, None) == ["--depth", "1", "--single-branch"]
    assert _clone_boundary_args(1, "7 weeks ago") == ["--shallow-since", "7 weeks ago", "--single-branch"]
    assert _clone_boundary_args(0, None) == []


def test_clone_rejects_dash_prefixed_repo_before_running_git() -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run", return_value=(0, "", "")) as mock_run:
        result = git_clone.invoke({"repo": "--upload-pack=touch owned-marker"})

    assert result.startswith("[INVALID] repo")
    mock_run.assert_not_called()


def test_clone_rejects_dash_prefixed_branch_before_running_git() -> None:
    from tools.repo_clone import git_clone

    with patch("tools.repo_clone._run", return_value=(0, "", "")) as mock_run:
        result = git_clone.invoke({"repo": "acme/repo", "branch": "--upload-pack=touch owned-marker"})

    assert result.startswith("[INVALID] branch")
    mock_run.assert_not_called()


def test_try_bare_clone_separates_url_from_options(tmp_path: Path) -> None:
    from tools.repo_clone import _try_bare_clone

    with patch("tools.repo_clone._run", return_value=(0, "", "")) as mock_run:
        _try_bare_clone("https://example.com/repo.git", "main", 1, None, cwd=tmp_path, bare_dir=tmp_path / "repo.git")

    cmd = mock_run.call_args.args[0]
    assert cmd[cmd.index("--") + 1] == "https://example.com/repo.git"


def test_validate_since_rejects_flag_like_value() -> None:
    from tools.repo_clone import _validate_since

    with pytest.raises(ValueError, match="starts with '-'"):
        _validate_since("--upload-pack=evil")


def test_is_shallow_since_empty_window_matches_git_bug_message() -> None:
    from tools.repo_clone import _is_shallow_since_empty_window

    assert _is_shallow_since_empty_window("7 weeks ago", "fatal: error processing shallow info: 4\n")
    assert not _is_shallow_since_empty_window(None, "fatal: error processing shallow info: 4\n")
    assert not _is_shallow_since_empty_window("7 weeks ago", "fatal: some other failure\n")


def test_try_bare_clone_falls_back_to_depth_one_on_empty_since_window(tmp_path: Path) -> None:
    """Reproduces a real git/GitHub bug: --shallow-since past the branch's last commit
    fails with 'error processing shallow info: 4' instead of an empty shallow clone."""
    from tools.repo_clone import _try_bare_clone

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if "--shallow-since" in cmd:
            return 128, "", "fatal: error processing shallow info: 4\n"
        return 0, "", ""

    bare_dir = tmp_path / "repo.git"
    with patch("tools.repo_clone._run", side_effect=fake_run):
        rc, _err, fell_back = _try_bare_clone(
            "https://example.com/repo.git", "main", 1, "10 years ago", cwd=tmp_path, bare_dir=bare_dir
        )

    assert rc == 0
    assert fell_back is True
    assert len(calls) == 2
    assert "--shallow-since" in calls[0]
    assert calls[1] == [
        "git",
        "clone",
        "--bare",
        "--depth",
        "1",
        "--single-branch",
        "--branch",
        "main",
        "--",
        "https://example.com/repo.git",
        str(bare_dir),
    ]


def test_try_fetch_falls_back_to_depth_one_on_empty_since_window(tmp_path: Path) -> None:
    from tools.repo_clone import _try_fetch

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if "--shallow-since" in cmd:
            return 128, "", "fatal: error processing shallow info: 4\n"
        return 0, "", ""

    with patch("tools.repo_clone._run", side_effect=fake_run):
        rc, _err, fell_back = _try_fetch(1, "10 years ago", "main", cwd=tmp_path)

    assert rc == 0
    assert fell_back is True
    assert len(calls) == 2
    assert calls[1] == ["git", "fetch", "--quiet", "--depth", "1", "origin", "+refs/heads/main:refs/heads/main"]


@patch("abt.infra.io.workspace.get_run_results_dir")
@patch("tools.repo_clone._run", side_effect=_fake_run_always_ok)
def test_clone_uses_shallow_since_instead_of_depth(mock_run: MagicMock, mock_rrd: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    result = git_clone_invoke("acme/my-repo", since="7 weeks ago")
    assert "Ready:" in result

    clone_cmds = [c.args[0] for c in mock_run.call_args_list if c.args[0][:3] == ["git", "clone", "--bare"]]
    assert len(clone_cmds) == 1
    assert "--shallow-since" in clone_cmds[0]
    assert "7 weeks ago" in clone_cmds[0]
    assert "--depth" not in clone_cmds[0]
    assert "--single-branch" in clone_cmds[0]


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_idempotent(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """If repo already exists with a populated worktree, refresh instead of re-cloning."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    repos_root = tmp_path / "target" / "repos"
    repo_dir = repos_root / "acme___my-repo"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / "README.md").write_text("cached\n", encoding="utf-8")

    def fake_run(cmd, **_kw):
        if len(cmd) >= 3 and cmd[0:2] == ["git", "rev-parse"]:
            return 0, "deadbeef", ""
        if len(cmd) >= 2 and cmd[0:2] == ["git", "ls-files"]:
            return 0, "README.md\n", ""
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/my-repo")

    assert "Ready:" in result
    assert "Do not call git_clone again" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_empty_worktree_reclones(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """A directory with only .git (no files) is removed and re-cloned."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    repos_root = tmp_path / "target" / "repos"
    repo_dir = repos_root / "acme___empty"
    (repo_dir / ".git").mkdir(parents=True)

    with patch("tools.repo_clone._run", side_effect=_fake_run_always_ok):
        result = git_clone_invoke("acme/empty")

    assert "Ready:" in result
    assert "Do not call git_clone again" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_worktree_root_scopes_to_workflow_run_when_set(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """A retried node (fresh agent_run_dir each iteration) must resolve to the SAME
    worktree root as its sibling/earlier iteration when they share a workflow_run_id —
    that's what lets a retry skip re-cloning repos a prior iteration already checked out."""
    from abt.infra.io.workspace import agent_run_dir_var, workflow_run_id_var

    from tools.repo_clone import _worktree_root

    mock_rrd.return_value = tmp_path / "target" / "run_results"

    pr_token = workflow_run_id_var.set("workflow-run-42")
    try:
        ard_token_1 = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "workflow-run-42__node_i1")
        try:
            first = _worktree_root()
        finally:
            agent_run_dir_var.reset(ard_token_1)

        ard_token_2 = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "workflow-run-42__node_i2")
        try:
            second = _worktree_root()
        finally:
            agent_run_dir_var.reset(ard_token_2)
    finally:
        workflow_run_id_var.reset(pr_token)

    assert first == second == tmp_path / "target" / "run_results" / "workflow-run-42" / "repos"


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_worktree_root_falls_back_to_agent_run_dir_when_no_workflow_run_id(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Outside a workflow (bare `abt run`), behavior is unchanged: fully isolated per dispatch."""
    from abt.infra.io.workspace import agent_run_dir_var

    from tools.repo_clone import _worktree_root

    mock_rrd.return_value = tmp_path / "target" / "run_results"

    ard_token_1 = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "run-a")
    try:
        first = _worktree_root()
    finally:
        agent_run_dir_var.reset(ard_token_1)

    ard_token_2 = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "run-b")
    try:
        second = _worktree_root()
    finally:
        agent_run_dir_var.reset(ard_token_2)

    assert first == tmp_path / "target" / "run_results" / "run-a" / "repos"
    assert second == tmp_path / "target" / "run_results" / "run-b" / "repos"
    assert first != second


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_and_read_tools_agree_on_repos_root(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Regression: `clone` (`repo_clone._worktree_root`) and the read/investigation tools
    (`repo_search`/`file_read`/etc., resolved via `tool_exec.repos_root`) MUST resolve to the
    identical directory in every scenario, or a node other than the one that ran `clone`
    reports "[ERROR] Repository ... not found ... No repos cloned yet" even though the repo
    is right there — caught live via a real two-node workflow dispatch before this test existed."""
    from abt.infra.io.workspace import agent_run_dir_var, workflow_run_id_var
    from abt.packages.tool_exec import repos_root as tool_exec_repos_root

    from tools.repo_clone import _worktree_root as clone_worktree_root

    mock_rrd.return_value = tmp_path / "target" / "run_results"

    # Scenario 1: outside a workflow (no workflow_run_id_var) — per-dispatch, but still agreeing.
    ard_token = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "run-a")
    try:
        assert clone_worktree_root() == tool_exec_repos_root()
    finally:
        agent_run_dir_var.reset(ard_token)

    # Scenario 2: inside a workflow — two different node dirs, same workflow_run_id, both
    # tools must land on the SAME shared directory regardless of which node calls which tool.
    pr_token = workflow_run_id_var.set("workflow-run-99")
    try:
        ard_token_a = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "workflow-run-99__node-a_i1")
        try:
            clone_side = clone_worktree_root()
        finally:
            agent_run_dir_var.reset(ard_token_a)

        ard_token_b = agent_run_dir_var.set(tmp_path / "target" / "run_results" / "workflow-run-99__node-b_i1")
        try:
            read_side = tool_exec_repos_root()
        finally:
            agent_run_dir_var.reset(ard_token_b)

        assert clone_side == read_side
    finally:
        workflow_run_id_var.reset(pr_token)


def test_worktree_already_current_true_when_head_matches_origin_branch() -> None:
    from tools.repo_clone import _worktree_already_current

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return 0, "deadbeef\n", ""
        if cmd[:3] == ["git", "rev-parse", "--verify"] and cmd[-1] == "origin/main":
            return 0, "deadbeef\n", ""
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "origin/main":
            return 0, "deadbeef\n", ""
        return 1, "", "unexpected call"

    with patch("tools.repo_clone._run", side_effect=fake_run), patch("pathlib.Path.exists", return_value=True):
        assert _worktree_already_current(Path("/fake/wt"), Path("/fake/bare"), "main") is True


def test_worktree_already_current_true_via_bare_branch_fallback() -> None:
    """A `git clone --bare` (no explicit fetch refspec, as this codebase does) never creates
    `refs/remotes/origin/<branch>` — only the plain `<branch>` ref resolves. Regression for the
    bug where this check only tried `origin/<branch>` and so silently never reused a worktree
    against any bare cache produced by this codebase's own clone command."""
    from tools.repo_clone import _worktree_already_current

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return 0, "deadbeef\n", ""
        if cmd[:3] == ["git", "rev-parse", "--verify"] and cmd[-1] == "origin/main":
            return 1, "", "unknown revision"
        if cmd[:3] == ["git", "rev-parse", "--verify"] and cmd[-1] == "main":
            return 0, "deadbeef\n", ""
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "main":
            return 0, "deadbeef\n", ""
        return 1, "", "unexpected call"

    with patch("tools.repo_clone._run", side_effect=fake_run), patch("pathlib.Path.exists", return_value=True):
        assert _worktree_already_current(Path("/fake/wt"), Path("/fake/bare"), "main") is True


def test_worktree_already_current_false_when_head_diverges_from_origin_branch() -> None:
    from tools.repo_clone import _worktree_already_current

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return 0, "deadbeef\n", ""
        if cmd[:3] == ["git", "rev-parse", "--verify"] and cmd[-1] == "origin/main":
            return 0, "newer-commit\n", ""
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "origin/main":
            return 0, "newer-commit\n", ""
        return 1, "", "unexpected call"

    with patch("tools.repo_clone._run", side_effect=fake_run), patch("pathlib.Path.exists", return_value=True):
        assert _worktree_already_current(Path("/fake/wt"), Path("/fake/bare"), "main") is False


def test_worktree_already_current_false_when_no_git_dir() -> None:
    from tools.repo_clone import _worktree_already_current

    assert _worktree_already_current(Path("/nonexistent/wt"), Path("/fake/bare"), "main") is False


def test_worktree_already_current_false_when_branch_unresolvable() -> None:
    from tools.repo_clone import _worktree_already_current

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "rev-parse"] and cmd[-1] == "HEAD":
            return 0, "deadbeef\n", ""
        return 1, "", "unknown revision"

    with patch("tools.repo_clone._run", side_effect=fake_run), patch("pathlib.Path.exists", return_value=True):
        assert _worktree_already_current(Path("/fake/wt"), Path("/fake/bare"), "main") is False


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_create_worktree_skips_rebuild_when_already_current(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """The second `clone` call for a repo a sibling iteration already checked out at the
    same commit must not run `git worktree add` again — regression for the trace where a
    retried subagent re-cloned the same 6 repos from scratch on every re-dispatch."""
    from tools.repo_clone import _create_worktree

    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()

    worktree_add_calls = 0

    def fake_run(cmd, **_kw):
        nonlocal worktree_add_calls
        if cmd[:3] == ["git", "worktree", "add"]:
            worktree_add_calls += 1
            _create_worktree_git_marker(cmd)
            return 0, "", ""
        if cmd[:2] == ["git", "rev-parse"]:
            return 0, "deadbeef\n", ""
        return 0, "", ""

    with patch("tools.repo_clone._run", side_effect=fake_run):
        _create_worktree(bare_dir, "acme___repo", "main", [])
        _create_worktree(bare_dir, "acme___repo", "main", [])

    assert worktree_add_calls == 1


def test_create_worktree_raises_when_git_worktree_add_reports_success_but_git_dir_missing(
    tmp_path: Path,
) -> None:
    """A worktree the exit code reports as created must exist before success is claimed."""
    from tools.repo_clone import _create_worktree

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()

    def fake_run(cmd, **_kw):
        # Every command "succeeds" but never touches disk -- reproduces `git worktree add`
        # reporting exit 0 without the worktree actually landing at wt_dir.
        return 0, "", ""

    with (
        patch("tools.repo_clone._run", side_effect=fake_run),
        patch("tools.repo_clone._worktree_root", return_value=tmp_path / "worktrees"),
        pytest.raises(RuntimeError, match="reported success"),
    ):
        _create_worktree(bare_dir, "acme___ghost-repo", "main", [])


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_reports_error_instead_of_raising_on_worktree_lock_timeout(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """`_acquire_lock` raises TimeoutError (not RuntimeError) on contention -- `clone` must
    surface that as an `[ERROR]` tool result, not let it escape as an uncaught exception."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    with (
        patch("tools.repo_clone._run", side_effect=_fake_run_always_ok),
        patch("tools.repo_clone._acquire_lock", side_effect=TimeoutError("Could not acquire clone lock")),
    ):
        result = git_clone_invoke("acme/contended-repo")

    assert "[ERROR]" in result
    assert "acme/contended-repo" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_wildcard_expansion(mock_rrd: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    import json

    gh_output = json.dumps([{"nameWithOwner": "acme/repo-a"}, {"nameWithOwner": "acme/repo-b"}])

    def fake_run(cmd, **_kw):
        if "gh" in cmd:
            return 0, gh_output, ""
        return 0, "", ""

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/*")

    assert "acme___repo-a" in result
    assert "acme___repo-b" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_wildcard_exceeds_max(mock_rrd: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    import json

    # Return max_repos+1 repos to trigger the cap error
    repos = [{"nameWithOwner": f"acme/repo-{i}"} for i in range(11)]
    gh_output = json.dumps(repos)

    with patch("tools.repo_clone._run", return_value=(0, gh_output, "")):
        result = git_clone_invoke("acme/*", max_repos=10)

    assert "[ERROR]" in result
    assert "max_repos" in result or "limit" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_failure_cleanup(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """On clone failure, partial directory is removed."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    with patch("tools.repo_clone._run", return_value=(1, "", "fatal: repo not found")):
        result = git_clone_invoke("acme/bad-repo")

    assert "[ERROR]" in result
    repos_root = tmp_path / "target" / "repos"
    assert not (repos_root / "acme___bad-repo").exists()


# ---------------------------------------------------------------------------
# Clone options: depth, branch, sparse
# ---------------------------------------------------------------------------


@patch("tools.repo_clone._run", side_effect=_fake_run_always_ok)
@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_explicit_depth_zero_is_full(mock_rrd: MagicMock, mock_run: MagicMock, tmp_path: Path) -> None:
    """Agent can explicitly pass depth=0 to get full history."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    result = git_clone_invoke("acme/my-repo", depth=0)
    assert "repo_name=" in result
    clone_cmds = [
        call.args[0]
        for call in mock_run.call_args_list
        if call.args and len(call.args[0]) >= 2 and call.args[0][:2] == ["git", "clone"]
    ]
    assert clone_cmds, "expected at least one git clone invocation"
    assert all("--depth" not in cmd for cmd in clone_cmds)
    assert all("--single-branch" not in cmd for cmd in clone_cmds)


@patch("tools.repo_clone._run", side_effect=_fake_run_always_ok)
@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_invoke_default_depth_shallow(mock_rrd: MagicMock, mock_run: MagicMock, tmp_path: Path) -> None:
    """clone() default depth is shallow (--depth 1 --single-branch)."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    result = git_clone_invoke("acme/my-repo")
    assert "repo_name=" in result
    clone_cmds = [
        call.args[0]
        for call in mock_run.call_args_list
        if call.args and len(call.args[0]) >= 2 and call.args[0][:2] == ["git", "clone"]
    ]
    assert clone_cmds, "expected at least one git clone invocation"
    assert all("--depth" in cmd and "--single-branch" in cmd for cmd in clone_cmds)


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_create_worktree_sets_sparse_paths_after_worktree_add(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Sparse paths reach ``git sparse-checkout set --`` once the worktree exists."""
    from tools.repo_clone import _create_worktree

    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        if cmd[:3] == ["git", "worktree", "add"]:
            _create_worktree_git_marker(cmd)
        return 0, "", ""

    with patch("tools.repo_clone._run", side_effect=fake_run):
        _create_worktree(bare_dir, "acme___repo", "main", ["dags/", "plugins/"])

    sparse = [c for c in calls if c[:3] == ["git", "sparse-checkout", "set"]]
    assert sparse == [["git", "sparse-checkout", "set", "--", "dags/", "plugins/"]]


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_create_worktree_raises_when_sparse_checkout_fails(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """A failed ``git sparse-checkout set`` must not be reported as ready, nor leave a full checkout readable."""
    from tools.repo_clone import _create_worktree, _worktree_root

    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()

    def fake_run(cmd, **_kw):
        if cmd[:3] == ["git", "worktree", "add"]:
            _create_worktree_git_marker(cmd)
        if cmd[:3] == ["git", "sparse-checkout", "set"]:
            return 128, "", "fatal: unsupported"
        return 0, "", ""

    with (
        patch("tools.repo_clone._run", side_effect=fake_run),
        pytest.raises(RuntimeError, match=r"sparse-checkout failed \(exit 128\).*unsupported"),
    ):
        _create_worktree(bare_dir, "acme___repo", "main", ["dags/"])

    assert not (_worktree_root() / "acme___repo").exists()


def test_sparse_paths_flag_injection_rejected(tmp_path: Path) -> None:
    """A sparse path starting with '-' must be rejected before git is called."""
    from tools.repo_clone import _validate_sparse_paths

    with pytest.raises(ValueError, match="interpreted as a git flag"):
        _validate_sparse_paths(["--stdin"])


def test_sparse_paths_absolute_rejected(tmp_path: Path) -> None:
    from tools.repo_clone import _validate_sparse_paths

    with pytest.raises(ValueError, match="absolute"):
        _validate_sparse_paths(["/etc"])


def test_sparse_paths_traversal_rejected(tmp_path: Path) -> None:
    from tools.repo_clone import _validate_sparse_paths

    with pytest.raises(ValueError, match="traversal"):
        _validate_sparse_paths(["../outside"])


# ---------------------------------------------------------------------------
# _fetch_update failure
# ---------------------------------------------------------------------------


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_fetch_main_falls_back_to_master(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """When origin/main is missing, fetch resets to master and reports the resolved branch."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    bare_dir = tmp_path / "target" / "repos" / ".bare" / "acme___tools"
    bare_dir.mkdir(parents=True)
    (bare_dir / "HEAD").write_text("ref: refs/heads/main\n")

    def fake_run(cmd, *args, **kwargs):
        if len(cmd) >= 3 and cmd[0:2] == ["git", "rev-parse"]:
            return (0, "deadbeef", "")
        if len(cmd) >= 2 and cmd[0:2] == ["git", "ls-files"]:
            return (0, "README.md\n", "")
        if len(cmd) >= 4 and cmd[0:3] == ["git", "fetch", "--quiet"] and "origin" in cmd:
            refspec = cmd[-1]
            if refspec == "+refs/heads/main:refs/heads/main":
                return (1, "", "fatal: couldn't find remote ref main")
            if refspec == "+refs/heads/master:refs/heads/master":
                return (0, "", "")
        if cmd[:3] == ["git", "reset", "--hard"]:
            return (0, "", "")
        if cmd[:3] == ["git", "checkout"]:
            return (0, "", "")
        _create_worktree_git_marker(cmd)
        return (0, "", "")

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/tools", branch="main")

    assert "[ERROR]" not in result
    assert "master" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_fetch_failure_reclones(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """When refresh fails on a populated repo, fall back to a fresh clone."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    repos_root = tmp_path / "target" / "repos"
    repo_dir = repos_root / "acme___my-repo"
    (repo_dir / ".git").mkdir(parents=True)
    (repo_dir / "README.md").write_text("cached\n", encoding="utf-8")

    def fake_run(cmd, **_kw):
        if len(cmd) >= 4 and cmd[0:3] == ["git", "fetch", "--quiet"]:
            return 1, "", "fatal: network error"
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/my-repo")

    assert "Ready:" in result
    assert "Do not call git_clone again" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_lock_released_on_fetch_error(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Lock is always released via finally, even when fetch fails."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    repos_root = tmp_path / "target" / "repos"
    repo_dir = repos_root / "acme___lock-test"
    (repo_dir / ".git").mkdir(parents=True)

    with patch("tools.repo_clone._run", return_value=(1, "", "fatal: error")):
        git_clone_invoke("acme/lock-test")

    # Lock dir must be gone after the call
    lock = repos_root / ".lock-acme___lock-test"
    assert not lock.exists()


# ---------------------------------------------------------------------------
# Stale non-.git directory cleaned before re-clone
# ---------------------------------------------------------------------------


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_stale_dir_cleaned(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """A directory at the bare-cache path without a HEAD file is removed before cloning."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)
    bare_root = tmp_path / "target" / "repos" / ".bare"
    # A stale dir WITHOUT HEAD (e.g. failed previous clone) — not recognized as bare
    stale = bare_root / "acme___stale-repo"
    stale.mkdir(parents=True)
    (stale / "some_leftover_file.txt").write_text("stale")

    with patch("tools.repo_clone._run", side_effect=_fake_run_always_ok):
        result = git_clone_invoke("acme/stale-repo")

    assert "Ready:" in result
    # Stale file must be gone
    assert not (stale / "some_leftover_file.txt").exists()


# ---------------------------------------------------------------------------
# Wildcard edge cases
# ---------------------------------------------------------------------------


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_wildcard_gh_failure(mock_rrd: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    with patch("tools.repo_clone._run", return_value=(1, "", "error: not authenticated")):
        result = git_clone_invoke("acme/*")

    assert "[ERROR]" in result
    assert "gh repo list" in result or "authenticated" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_wildcard_bad_json(mock_rrd: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    with patch("tools.repo_clone._run", return_value=(0, "this is not json {{{", "")):
        result = git_clone_invoke("acme/*")

    assert "[ERROR]" in result
    assert "parse" in result.lower()


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_wildcard_empty_result(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Wildcard with 0 repos returns a friendly message, not an error."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    with patch("tools.repo_clone._run", return_value=(0, "[]", "")):
        result = git_clone_invoke("empty-org/*")

    assert "[ERROR]" not in result
    assert "No repositories found" in result


# ---------------------------------------------------------------------------
# FileNotFoundError in _run (missing gh/git binary)
# ---------------------------------------------------------------------------


def test_run_returns_error_tuple_when_command_not_found() -> None:
    """If the binary is not on PATH, _run returns (1, '', error message) instead of raising."""
    from tools.repo_clone import _run

    rc, out, err = _run(["_nonexistent_binary_xyz_"])
    assert rc == 1
    assert "not found" in err.lower() or "installed" in err.lower()
    assert out == ""


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_repo_gh_not_installed_returns_error(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Wildcard expansion with gh not installed returns a friendly [ERROR] message."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    # Simulate _run returning the FileNotFoundError-derived error tuple
    with patch("tools.repo_clone._run", return_value=(1, "", "Command not found: 'gh'. Is it installed and on PATH?")):
        result = git_clone_invoke("acme/*")

    assert "[ERROR]" in result


# ---------------------------------------------------------------------------
# max_repos hard cap
# ---------------------------------------------------------------------------


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_wildcard_max_repos_capped_at_50(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Agent passing max_repos>50 gets clamped to 50."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    import json

    repos = [{"nameWithOwner": f"acme/repo-{i}"} for i in range(51)]
    gh_output = json.dumps(repos)

    with patch("tools.repo_clone._run", return_value=(0, gh_output, "")):
        result = git_clone_invoke("acme/*", max_repos=50)

    assert "[ERROR]" in result
    assert "Do NOT increase max_repos" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
@pytest.mark.parametrize("max_repos", [0, -1, 51])
def test_clone_wildcard_max_repos_must_be_in_range(mock_rrd: MagicMock, tmp_path: Path, max_repos: int) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    result = git_clone_invoke("acme/*", max_repos=max_repos)

    assert "[ERROR]" in result
    assert "max_repos must be between 1 and 50" in result


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_wildcard_error_does_not_invite_retry(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """Error message must not contain 'Increase max_repos'."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    import json

    repos = [{"nameWithOwner": f"acme/repo-{i}"} for i in range(11)]
    gh_output = json.dumps(repos)

    with patch("tools.repo_clone._run", return_value=(0, gh_output, "")):
        result = git_clone_invoke("acme/*", max_repos=10)

    assert "Increase max_repos" not in result
    assert "Do NOT increase max_repos" in result


# ---------------------------------------------------------------------------
# Disk-full error produces actionable message
# ---------------------------------------------------------------------------


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_disk_full_returns_actionable_error(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """'No space left on device' git error returns shallow-clone suggestion."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    def fake_run(cmd, **_kw):
        if len(cmd) >= 2 and cmd[0:2] == ["git", "clone"]:
            return 128, "", "fatal: write error: No space left on device"
        if "ls-remote" in cmd:
            return 0, "ref: refs/heads/main\tHEAD\n", ""
        return 0, "", ""

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/huge-repo")

    assert "[ERROR]" in result
    assert "disk full" in result
    assert "depth=1" in result


# ---------------------------------------------------------------------------
# Scratch workspace vanishing mid-clone
# ---------------------------------------------------------------------------


def _fake_bare_clone(cmd: list[str]) -> None:
    """Fake `git clone --bare`'s real-world side effect: create the target dir with a
    HEAD file, same shape `_ensure_bare_cache` checks via `is_bare`."""
    bare_dir = Path(cmd[-1])
    bare_dir.mkdir(parents=True, exist_ok=True)
    (bare_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_retries_once_when_scratch_vanishes_before_worktree_add(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """If the bare-clone cache directory disappears out from under `git worktree add`
    moments after `_ensure_bare_cache` handed it back as valid, clone must rebuild and
    retry once instead of surfacing a bare, unrecoverable [ERROR]. `_ensure_bare_cache`'s
    own fetch step already re-clones on any failure (see
    test_clone_repo_fetch_failure_reclones); `_create_worktree` needs the same recovery.

    The retry decision is driven by real directory state (`bare_dir.is_dir()`), not by
    matching git's stderr text -- this test actually deletes `bare_dir` on disk rather
    than just returning a particular error string.
    """
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    calls = {"worktree_add": 0}

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "clone"] and "--bare" in cmd:
            _fake_bare_clone(cmd)
            return 0, "", ""
        if cmd[:3] == ["git", "worktree", "add"]:
            calls["worktree_add"] += 1
            # `_create_worktree` tries `origin/<branch>` then falls back to plain
            # `<branch>` -- both share the SAME cwd, so deleting it makes both fail
            # identically; only rebuilding the bare cache (the outer retry) recovers.
            if calls["worktree_add"] <= 2:
                shutil.rmtree(Path(_kw["cwd"]), ignore_errors=True)
                return 128, "", "fatal: Unable to read current working directory: No such file or directory"
            _create_worktree_git_marker(cmd)
            return 0, "", ""
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/my-repo")

    assert "Ready:" in result
    assert calls["worktree_add"] == 3


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_gives_up_after_one_retry_when_scratch_keeps_vanishing(mock_rrd: MagicMock, tmp_path: Path) -> None:
    """If the bare cache never actually materializes on disk (the workspace keeps
    vanishing, not just once), clone must still surface a clear [ERROR] rather than
    retrying forever."""
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "clone"] and "--bare" in cmd:
            return 0, "", ""  # reports success but never creates bare_dir on disk
        if cmd[:3] == ["git", "worktree", "add"]:
            return 128, "", "fatal: Unable to read current working directory: No such file or directory"
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/my-repo")

    assert "[ERROR]" in result


# ---------------------------------------------------------------------------
# _cache_is_fresh / _ref_exists: unit tests (no subprocess, no workspace)
# ---------------------------------------------------------------------------


def test_cache_is_fresh_returns_false_when_no_fetch_head(tmp_path: Path) -> None:
    from tools.repo_clone import _cache_is_fresh

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    assert _cache_is_fresh(bare_dir, "main", 1, None) is False


def test_cache_is_fresh_returns_false_when_ref_absent(tmp_path: Path) -> None:
    """FETCH_HEAD present and fresh, but refs/heads/main missing → poisoned cache → not fresh."""
    from tools.repo_clone import _cache_is_fresh

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    (bare_dir / "FETCH_HEAD").write_text("", encoding="utf-8")

    with patch("tools.repo_clone._run", return_value=(1, "", "fatal: Needed a single revision")):
        result = _cache_is_fresh(bare_dir, "main", 1, None)

    assert result is False


def test_cache_is_fresh_returns_true_when_ref_present_and_bound_matches(tmp_path: Path) -> None:
    """FETCH_HEAD fresh, refs/heads/main resolves, recorded bound matches request → fresh."""
    from tools.repo_clone import _cache_is_fresh, _write_bound_marker

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    (bare_dir / "FETCH_HEAD").write_text("", encoding="utf-8")
    _write_bound_marker(bare_dir, 1, None)

    with patch("tools.repo_clone._run", return_value=(0, "abc123\n", "")):
        result = _cache_is_fresh(bare_dir, "main", 1, None)

    assert result is True


def test_cache_is_fresh_returns_false_when_bound_mismatches(tmp_path: Path) -> None:
    """Recorded bound (depth=1) doesn't cover a broader request (depth=0) → not fresh."""
    from tools.repo_clone import _cache_is_fresh, _write_bound_marker

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    (bare_dir / "FETCH_HEAD").write_text("", encoding="utf-8")
    _write_bound_marker(bare_dir, 1, None)

    with patch("tools.repo_clone._run", return_value=(0, "abc123\n", "")):
        result = _cache_is_fresh(bare_dir, "main", 0, None)

    assert result is False


def test_cache_is_fresh_returns_false_when_no_bound_marker(tmp_path: Path) -> None:
    """No marker recorded (e.g. cache predates this code) → conservatively not fresh."""
    from tools.repo_clone import _cache_is_fresh

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    (bare_dir / "FETCH_HEAD").write_text("", encoding="utf-8")

    with patch("tools.repo_clone._run", return_value=(0, "abc123\n", "")):
        result = _cache_is_fresh(bare_dir, "main", 1, None)

    assert result is False


def test_cache_is_fresh_returns_false_when_expired(tmp_path: Path) -> None:
    """Expired FETCH_HEAD returns False without even calling git rev-parse."""
    import os
    import time

    from tools.repo_clone import _CACHE_TTL_SECONDS, _cache_is_fresh

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    fh = bare_dir / "FETCH_HEAD"
    fh.write_text("", encoding="utf-8")
    old_mtime = time.time() - _CACHE_TTL_SECONDS - 1
    os.utime(fh, (old_mtime, old_mtime))

    with patch("tools.repo_clone._run", side_effect=AssertionError("must not call git for expired cache")):
        result = _cache_is_fresh(bare_dir, "main", 1, None)

    assert result is False


def test_bound_marker_round_trip(tmp_path: Path) -> None:
    from tools.repo_clone import _read_bound_marker, _write_bound_marker

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    assert _read_bound_marker(bare_dir) is None

    _write_bound_marker(bare_dir, 1, "7 weeks ago")
    assert _read_bound_marker(bare_dir) == (1, "7 weeks ago")


def test_read_bound_marker_returns_none_on_corrupt_file(tmp_path: Path) -> None:
    from tools.repo_clone import _bound_marker_path, _read_bound_marker

    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    _bound_marker_path(bare_dir).write_text("not json", encoding="utf-8")

    assert _read_bound_marker(bare_dir) is None


@pytest.mark.parametrize(
    ("depth", "since", "boundary"),
    [
        (1, None, ["--depth", "1"]),
        (5, None, ["--depth", "5"]),
        (1, "7 weeks ago", ["--shallow-since", "7 weeks ago"]),
        (0, None, []),
    ],
)
def test_try_fetch_argv_has_only_fetch_options(
    tmp_path: Path, depth: int, since: str | None, boundary: list[str]
) -> None:
    """``git fetch`` rejects clone-only options (``--single-branch``) with exit 129."""
    from tools.repo_clone import _try_fetch

    with patch("tools.repo_clone._run", return_value=(0, "", "")) as run:
        _try_fetch(depth, since, "main", cwd=tmp_path)

    run.assert_called_once()
    assert run.call_args.args[0] == ["git", "fetch", "--quiet", *boundary, "origin", "+refs/heads/main:refs/heads/main"]


# ---------------------------------------------------------------------------
# Helper to invoke the @tool function directly (bypassing LangChain wrapping)
# ---------------------------------------------------------------------------


def git_clone_invoke(repo: str, **kwargs) -> str:
    from tools.repo_clone import git_clone

    return git_clone.invoke({"repo": repo, **kwargs})


# ---------------------------------------------------------------------------
# Real (non-mocked) integration test: proves the fetch-refspec fix actually
# advances refs/heads/<branch> in the bare cache, using a real local git repo
# as "origin" -- no _run patching, real subprocess calls throughout.
# ---------------------------------------------------------------------------


@patch("abt.infra.io.workspace.get_run_results_dir")
def test_second_clone_picks_up_new_upstream_commit(mock_rrd: MagicMock, tmp_path: Path) -> None:
    import subprocess

    from tools.repo_clone import git_clone

    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "-C", str(origin), "config", "user.email", "a@b.c"], check=True)
    subprocess.run(["git", "-C", str(origin), "config", "user.name", "t"], check=True)
    (origin / "f.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(origin), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(origin), "commit", "-q", "-m", "c1"], check=True)

    # Cache TTL forced to 0 so the second call below actually re-fetches instead
    # of taking the TTL fast path -- the whole point is to prove the fetch itself
    # advances the ref, not that skipping it is fine.
    with patch("tools.repo_clone._CACHE_TTL_SECONDS", 0):
        result1 = git_clone.invoke({"repo": f"https://fixtures.test{origin}", "branch": "main", "depth": 0})
        assert "Ready:" in result1

        subprocess.run(["git", "-C", str(origin), "rev-parse", "HEAD"], check=True)
        (origin / "f.txt").write_text("v2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(origin), "add", "f.txt"], check=True)
        subprocess.run(["git", "-C", str(origin), "commit", "-q", "-m", "c2"], check=True)

        result2 = git_clone.invoke({"repo": f"https://fixtures.test{origin}", "branch": "main", "depth": 0})
        assert "Ready:" in result2

    repos_root = tmp_path / "target" / "repos" / ".bare"
    bare_dir = next(repos_root.iterdir())
    log = subprocess.run(
        ["git", "log", "-1", "--format=%s", "refs/heads/main"], cwd=str(bare_dir), capture_output=True, text=True
    )
    assert log.returncode == 0
    assert log.stdout.strip() == "c2"


@pytest.mark.parametrize(("depth", "since"), [(1, None), (3, None), (1, "1 year ago"), (0, None)])
@patch("abt.infra.io.workspace.get_run_results_dir")
def test_cached_clone_is_refreshed_by_fetch_without_reclone(
    mock_rrd: MagicMock, tmp_path: Path, caplog: pytest.LogCaptureFixture, depth: int, since: str | None
) -> None:
    """Real git, every boundary shape: the second call must fetch into the existing cache, not re-clone it."""
    import logging
    import os
    import subprocess

    from tools.repo_clone import git_clone

    mock_rrd.return_value = tmp_path / "target" / "run_results"
    (tmp_path / "target" / "run_results").mkdir(parents=True)

    origin = tmp_path / "origin"
    origin.mkdir()
    git = ["git", "-C", str(origin), "-c", "user.email=a@b.c", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    # Old commits make every shallow bound (depth<=3, since=1 year ago) really truncate history.
    old_env = {**os.environ, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00"}
    for n in range(4):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"old{n}"], check=True, env=old_env)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "c2"], check=True)

    # Served through git's insteadOf as file://, because git ignores --depth for plain local paths.
    args = {
        "repo": f"https://fixtures.test{origin}",
        "branch": "main",
        "depth": depth,
        **({"since": since} if since else {}),
    }
    with patch("tools.repo_clone._CACHE_TTL_SECONDS", 0), caplog.at_level(logging.INFO, logger="tools.repo_clone"):
        assert "Ready:" in git_clone.invoke(args)
        bare_dir = next((tmp_path / "target" / "repos" / ".bare").iterdir())
        shallow = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"], cwd=str(bare_dir), capture_output=True, text=True
        )
        assert shallow.stdout.strip() == ("true" if depth or since else "false")

        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "c3"], check=True)
        # A failed fetch deletes and re-clones the cache dir, which would remove this file.
        marker = bare_dir / "reuse-marker"
        marker.write_text("x", encoding="utf-8")
        caplog.clear()
        assert "Ready:" in git_clone.invoke(args)

    assert marker.exists()
    assert not [r for r in caplog.records if "fetch failed" in r.getMessage()]
    assert any("cache hit" in r.getMessage() for r in caplog.records)
    log = subprocess.run(
        ["git", "log", "-1", "--format=%s", "refs/heads/main"], cwd=str(bare_dir), capture_output=True, text=True
    )
    assert log.stdout.strip() == "c3"


def test_run_converts_timeout_into_error_tuple() -> None:
    import subprocess

    from tools.repo_clone import _run

    with patch("tools.repo_clone.subprocess.run", side_effect=subprocess.TimeoutExpired(["git", "clone"], 5)):
        rc, _, err = _run(["git", "clone", "--bare"], timeout=5)
    assert rc == 124
    assert "timed out after 5s" in err


@patch("tools.repo_clone._repos_root")
@patch("abt.infra.io.workspace.get_run_results_dir")
def test_clone_timeout_returns_error_without_retrying_and_removes_partial_cache(
    mock_rrd: MagicMock, mock_root: MagicMock, tmp_path: Path
) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    root = _make_repos_root(tmp_path)
    mock_root.return_value = root

    clone_calls = []

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "clone"] and "--bare" in cmd:
            clone_calls.append(cmd)
            bare = Path(cmd[-1])
            bare.mkdir(parents=True)
            (bare / "HEAD").write_text("ref: refs/heads/main\n")
            return 124, "", "git clone timed out after 180s"
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/huge-repo")

    assert result.startswith("[ERROR]")
    assert "timed out" in result
    assert len(clone_calls) == 1  # no retry on the fallback branch
    assert not (root / "acme___huge-repo").exists()


def test_run_timeout_message_keeps_fractional_seconds() -> None:
    import subprocess

    from tools.repo_clone import _run

    with patch("tools.repo_clone.subprocess.run", side_effect=subprocess.TimeoutExpired(["git", "clone"], 0.01)):
        _, _, err = _run(["git", "clone", "--bare"], timeout=0.01)
    assert "timed out after 0.01s" in err


def test_detect_default_branch_timeout_returns_none() -> None:
    import subprocess

    from tools.repo_clone import _resolve_branch

    with patch("tools.repo_clone.subprocess.run", side_effect=subprocess.TimeoutExpired(["git", "ls-remote"], 15)):
        assert _resolve_branch("https://example.invalid/acme/repo.git", "main") == "main"


@patch("tools.repo_clone._repos_root")
@patch("abt.infra.io.workspace.get_run_results_dir")
def test_fetch_timeout_keeps_existing_cache_and_skips_retries(
    mock_rrd: MagicMock, mock_root: MagicMock, tmp_path: Path
) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    root = _make_repos_root(tmp_path)
    mock_root.return_value = root
    bare = root / "acme___big-repo"
    bare.mkdir()
    (bare / "HEAD").write_text("ref: refs/heads/main\n")
    (bare / "cached-object").write_text("expensive to re-download")
    cmds: list[list[str]] = []

    def fake_run(cmd, **_kw):
        cmds.append(cmd)
        if cmd[:2] == ["git", "fetch"]:
            return 124, "", "git fetch timed out after 120s"
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/big-repo")

    assert result.startswith("[ERROR]")
    assert "timed out" in result
    assert [c[:2] for c in cmds].count(["git", "fetch"]) == 1  # no master fallback fetch
    assert not any(c[:2] == ["git", "clone"] for c in cmds)  # no re-clone
    assert (bare / "cached-object").exists()  # a transient timeout must not destroy a healthy cache


@patch("tools.repo_clone._repos_root")
@patch("abt.infra.io.workspace.get_run_results_dir")
def test_fallback_fetch_timeout_keeps_existing_cache(mock_rrd: MagicMock, mock_root: MagicMock, tmp_path: Path) -> None:
    mock_rrd.return_value = tmp_path / "target" / "run_results"
    root = _make_repos_root(tmp_path)
    mock_root.return_value = root
    bare = root / "acme___old-repo"
    bare.mkdir()
    (bare / "HEAD").write_text("ref: refs/heads/master\n")
    (bare / "cached-object").write_text("expensive to re-download")

    def fake_run(cmd, **_kw):
        if cmd[:2] == ["git", "fetch"]:
            timed_out = cmd[-1].endswith("master:refs/heads/master")
            return (
                (124, "", "git fetch timed out after 120s") if timed_out else (1, "", "fatal: couldn't find remote ref")
            )
        return _fake_run_always_ok(cmd, **_kw)

    with patch("tools.repo_clone._run", side_effect=fake_run):
        result = git_clone_invoke("acme/old-repo")

    assert result.startswith("[ERROR]")
    assert "timed out" in result
    assert (bare / "cached-object").exists()


def test_clone_subprocess_gets_the_github_token_as_a_host_scoped_header_not_in_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    from tools.repo_clone import _run

    pat = "fake-credential-0123456789"
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", pat)
    cmd = ["git", "ls-remote", "--symref", "--", "https://github.com/acme/repo.git", "HEAD"]

    with patch("tools.repo_clone.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        _run(cmd)

    env = mock_run.call_args.kwargs["env"]
    assert pat not in " ".join(mock_run.call_args.args[0])
    (index,) = [
        k.rsplit("_", 1)[1]
        for k, v in env.items()
        if k.startswith("GIT_CONFIG_KEY_") and v == "http.https://github.com/.extraheader"
    ]
    assert env[f"GIT_CONFIG_VALUE_{index}"].endswith(base64.b64encode(f"x-access-token:{pat}".encode()).decode())
    assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env
