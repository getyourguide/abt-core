"""Unit tests for remote skill fetching and materialization."""

import logging
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from abt.skills.refs import RemoteSkillRef, skill_directory_path, slug_from_ref
from abt.skills.remote_fetch import (
    _is_retryable_skill_fetch_error,
    _rate_limit_header_wait_seconds,
    fetch_remote_skill_directory,
    materialize_remote_skill,
)


def _http_error(code: int, headers: dict[str, str] | None = None) -> HTTPError:
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return HTTPError(url="https://api.github.com/x", code=code, msg="error", hdrs=msg, fp=None)


@pytest.fixture(autouse=True)
def _disable_mock_env(monkeypatch):
    """Ensure ABT_MOCK_EXTERNAL_CONTEXT is unset for these tests."""
    monkeypatch.delenv("ABT_MOCK_EXTERNAL_CONTEXT", raising=False)


class TestRemoteSkillOfflineDegradation:
    """A broken remote skill aborts a live compile but only warns offline (watch)."""

    def _agents_with_broken_skill(self) -> dict[str, object]:
        agent = SimpleNamespace(skills=["github(org/repo/skills/x/SKILL.md@main)"])
        return {"a1": agent}

    def test_strict_raises(self, tmp_path: Path) -> None:
        from abt.artifacts.compile_workflow.phase_finalize import _resolve_and_materialize_remote_skills
        from abt.exceptions import CompilationError

        with patch(
            "abt.skills.remote_fetch.fetch_remote_skill_directory",
            side_effect=RuntimeError("credentials not configured"),
        ):
            with pytest.raises(CompilationError, match="remote skill"):
                _resolve_and_materialize_remote_skills(
                    self._agents_with_broken_skill(), remote_skills_dir=tmp_path, live=True
                )

    def test_lax_degrades(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        from abt.artifacts.compile_workflow.phase_finalize import _resolve_and_materialize_remote_skills

        with patch(
            "abt.skills.remote_fetch.fetch_remote_skill_directory",
            side_effect=RuntimeError("credentials not configured"),
        ):
            with caplog.at_level(logging.WARNING):
                _resolve_and_materialize_remote_skills(
                    self._agents_with_broken_skill(), remote_skills_dir=tmp_path, live=False
                )
        assert any("degrading" in r.getMessage() and "remote skill" in r.getMessage() for r in caplog.records)

    def test_lax_reports_through_reporter_not_error_log(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """The console must show a reporter warning; an ERROR log record would print a timestamped logger line."""
        from abt.artifacts.compile_workflow.phase_finalize import _resolve_and_materialize_remote_skills
        from abt.contracts.events import CompileStep, get_event_bus

        steps: list[str] = []
        unsubscribe = get_event_bus().subscribe_type(CompileStep, lambda e: steps.append(e.message))
        try:
            with patch(
                "abt.skills.remote_fetch.fetch_remote_skill_directory",
                side_effect=RuntimeError("credentials not configured"),
            ):
                with caplog.at_level(logging.DEBUG):
                    _resolve_and_materialize_remote_skills(
                        self._agents_with_broken_skill(), remote_skills_dir=tmp_path, live=False
                    )
        finally:
            unsubscribe()
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert any(m.startswith("⚠") and "credentials not configured" in m for m in steps)


class TestAlwaysSkipExisting:
    """Guards fetch-if-missing and skip-if-present, regardless of the lazy-context flag."""

    def _agent(self) -> dict[str, object]:
        agent = SimpleNamespace(skills=["github(org/repo/skills/x/SKILL.md@main)"])
        return {"a1": agent}

    def test_skips_fetch_when_already_materialized(self, tmp_path: Path) -> None:
        from abt.artifacts.compile_workflow.phase_finalize import _resolve_and_materialize_remote_skills
        from abt.skills.refs import RemoteSkillRef, slug_from_ref

        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        skill_path = tmp_path / "github" / slug_from_ref(ref) / "SKILL.md"
        skill_path.parent.mkdir(parents=True)
        skill_path.write_text("already here", encoding="utf-8")

        with patch("abt.skills.remote_fetch.fetch_remote_skill_directory") as mock_fetch:
            _resolve_and_materialize_remote_skills(
                self._agent(),
                remote_skills_dir=tmp_path,
                live=True,
                always_skip_existing=True,
            )
        mock_fetch.assert_not_called()
        assert skill_path.read_text() == "already here", "existing skill content must not be overwritten"

    def test_fetches_when_missing_even_with_always_skip_existing(self, tmp_path: Path) -> None:
        """The exact regression: a skill dir wiped from disk (fresh workspace, partial
        ``target/`` clean) must still be re-fetched on a cache hit."""
        from abt.artifacts.compile_workflow.phase_finalize import _resolve_and_materialize_remote_skills
        from abt.skills.refs import RemoteSkillRef, slug_from_ref

        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        skill_path = tmp_path / "github" / slug_from_ref(ref) / "SKILL.md"
        assert not skill_path.exists()

        with patch(
            "abt.skills.remote_fetch.fetch_remote_skill_directory",
            return_value={"SKILL.md": "fetched content"},
        ) as mock_fetch:
            _resolve_and_materialize_remote_skills(
                self._agent(),
                remote_skills_dir=tmp_path,
                live=True,
                always_skip_existing=True,
            )
        mock_fetch.assert_called_once()
        assert skill_path.read_text() == "fetched content"

    def test_ignores_non_lazy_env_when_skill_already_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """always_skip_existing=True must skip re-fetch even when the project's own
        lazy-context flag is off (eager mode) -- the cache-hit fingerprint already
        proves the skill refs are unchanged, independent of that project setting."""
        monkeypatch.setenv("ABT_LAZY_CONTEXT", "0")
        from abt.artifacts.compile_workflow.phase_finalize import _resolve_and_materialize_remote_skills
        from abt.skills.refs import RemoteSkillRef, slug_from_ref

        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        skill_path = tmp_path / "github" / slug_from_ref(ref) / "SKILL.md"
        skill_path.parent.mkdir(parents=True)
        skill_path.write_text("already here", encoding="utf-8")

        with patch("abt.skills.remote_fetch.fetch_remote_skill_directory") as mock_fetch:
            _resolve_and_materialize_remote_skills(
                self._agent(),
                remote_skills_dir=tmp_path,
                live=True,
                always_skip_existing=True,
            )
        mock_fetch.assert_not_called()


class TestRehydrateRemoteSkillsFromManifest:
    """The public entry point every cache-hit branch calls."""

    def test_delegates_with_skip_existing_forced_on(self, tmp_path: Path) -> None:
        from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
        from abt.artifacts.compile_workflow.phase_finalize import rehydrate_remote_skills_from_manifest
        from abt.skills.refs import RemoteSkillRef, slug_from_ref

        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        skill_path = tmp_path / "target" / "skills" / "github" / slug_from_ref(ref) / "SKILL.md"

        manifest = WritableManifest(
            metadata=ManifestMetadata(
                abt_version="0.0.0",
                generated_at="2026-01-01T00:00:00+00:00",
                invocation_id="uuid",
                project_name="p",
            ),
            agents={
                "a1": AgentResource(
                    unique_id="agent.p.a1",
                    name="a1",
                    description="d",
                    source_path="agents/a1.md",
                    system_prompt="hi",
                    skills=["github(org/repo/skills/x/SKILL.md@main)"],
                ),
            },
            parent_map={"a1": []},
            child_map={"a1": []},
            skills=[],
            mcps=[],
        )

        with patch(
            "abt.skills.remote_fetch.fetch_remote_skill_directory",
            return_value={"SKILL.md": "fetched content"},
        ) as mock_fetch:
            rehydrate_remote_skills_from_manifest(manifest, tmp_path, live=True)
        mock_fetch.assert_called_once()
        assert skill_path.read_text() == "fetched content"

        # Second call: skill now on disk -- must not re-fetch.
        with patch("abt.skills.remote_fetch.fetch_remote_skill_directory") as mock_fetch_again:
            rehydrate_remote_skills_from_manifest(manifest, tmp_path, live=True)
        mock_fetch_again.assert_not_called()


class TestSkillFetch403Retryability:
    """A 403 is ambiguous on GitHub's API: real permission denial vs. rate limiting."""

    def test_plain_403_is_permanent(self):
        exc = RuntimeError("forbidden")
        exc.__cause__ = _http_error(403)
        assert _is_retryable_skill_fetch_error(exc) is False

    def test_403_with_ratelimit_remaining_zero_is_retryable(self):
        exc = RuntimeError("forbidden")
        exc.__cause__ = _http_error(403, {"X-RateLimit-Remaining": "0"})
        assert _is_retryable_skill_fetch_error(exc) is True

    def test_403_with_retry_after_is_retryable(self):
        exc = RuntimeError("forbidden")
        exc.__cause__ = _http_error(403, {"Retry-After": "30"})
        assert _is_retryable_skill_fetch_error(exc) is True

    def test_401_still_permanent(self):
        exc = RuntimeError("bad credentials")
        exc.__cause__ = _http_error(401)
        assert _is_retryable_skill_fetch_error(exc) is False

    def test_404_still_permanent(self):
        exc = RuntimeError("not found")
        exc.__cause__ = _http_error(404)
        assert _is_retryable_skill_fetch_error(exc) is False

    def test_5xx_still_retryable(self):
        exc = RuntimeError("server error")
        exc.__cause__ = _http_error(500)
        assert _is_retryable_skill_fetch_error(exc) is True


class TestRateLimitHeaderWaitSeconds:
    def test_retry_after_honored(self):
        assert _rate_limit_header_wait_seconds(_http_error(403, {"Retry-After": "12"})) == 12.0

    def test_retry_after_capped_at_ceiling(self):
        assert _rate_limit_header_wait_seconds(_http_error(403, {"Retry-After": "9999"})) == 60.0

    def test_rate_limit_reset_honored(self, monkeypatch):
        import time as time_module

        monkeypatch.setattr(time_module, "time", lambda: 1000.0)
        exc = _http_error(403, {"X-RateLimit-Reset": "1010"})
        assert _rate_limit_header_wait_seconds(exc) == 10.0

    def test_no_relevant_headers_returns_none(self):
        assert _rate_limit_header_wait_seconds(_http_error(403)) is None

    def test_unparseable_header_falls_through_to_none(self):
        assert _rate_limit_header_wait_seconds(_http_error(403, {"Retry-After": "not-a-number"})) is None


class TestSkillFetchRetryWiring:
    """Drives fetch_remote_skill_directory through the real Tenacity wrapper (not just the predicate)."""

    @patch("abt.skills.remote_fetch._skill_fetch_wait", return_value=0)
    @patch("abt.adapters.github.client.github_credentials_configured", return_value=True)
    def test_rate_limited_403_then_success_retries_through(self, mock_creds, mock_wait):
        rate_limited = RuntimeError("forbidden")
        rate_limited.__cause__ = _http_error(403, {"X-RateLimit-Remaining": "0"})
        success = {"SKILL.md": "---\nname: x\n---\nBody"}
        with patch(
            "abt.adapters.github.client.fetch_github_directory",
            side_effect=[rate_limited, rate_limited, success],
        ) as mock_fetch_dir:
            ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
            result = fetch_remote_skill_directory(ref)
        assert result == success
        assert mock_fetch_dir.call_count == 3
        assert mock_wait.called

    @patch("abt.skills.remote_fetch._skill_fetch_wait", return_value=0)
    @patch("abt.adapters.github.client.github_credentials_configured", return_value=True)
    def test_permanent_403_does_not_retry(self, mock_creds, mock_wait):
        permanent = RuntimeError("forbidden")
        permanent.__cause__ = _http_error(403)
        with (
            patch("abt.adapters.github.client.fetch_github_directory", side_effect=permanent) as mock_fetch_dir,
            pytest.raises(RuntimeError, match="forbidden"),
        ):
            ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
            fetch_remote_skill_directory(ref)
        assert mock_fetch_dir.call_count == 1
        assert not mock_wait.called


class TestSlugFromRef:
    def test_standard_path_includes_repo_and_ref(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/caveman/SKILL.md", ref="main")
        assert slug_from_ref(ref) == "org--repo--caveman--main"

    def test_different_repos_same_skill_name_no_collision(self):
        ref1 = RemoteSkillRef(provider="github", repo="owner1/repo1", path="skills/caveman/SKILL.md", ref="main")
        ref2 = RemoteSkillRef(provider="github", repo="owner2/repo2", path="skills/caveman/SKILL.md", ref="main")
        assert slug_from_ref(ref1) != slug_from_ref(ref2)

    def test_different_refs_same_repo_no_collision(self):
        ref1 = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        ref2 = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="v2.0")
        assert slug_from_ref(ref1) != slug_from_ref(ref2)

    def test_no_ref_omits_suffix(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="SKILL.md", ref=None)
        assert slug_from_ref(ref) == "org--repo--skill"

    def test_nested_path(self):
        ref = RemoteSkillRef(provider="github", repo="a/b", path="deep/nested/myskill/SKILL.md", ref="v1")
        assert slug_from_ref(ref) == "a--b--myskill--v1"

    def test_path_without_skill_md(self):
        ref = RemoteSkillRef(provider="github", repo="a/b", path="skills/foo/bar.md", ref=None)
        assert slug_from_ref(ref) == "a--b--bar-md"

    def test_trailing_slashes_handled(self):
        ref = RemoteSkillRef(provider="github", repo="a/b", path="/skills/x/SKILL.md/", ref=None)
        assert slug_from_ref(ref) == "a--b--x"

    def test_traversal_chars_sanitized(self):
        ref = RemoteSkillRef(provider="github", repo="../evil", path="../../etc/SKILL.md", ref=None)
        slug = slug_from_ref(ref)
        assert ".." not in slug
        assert "/" not in slug


class TestSkillDirectoryPath:
    def test_strips_skill_md_suffix(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        assert skill_directory_path(ref) == "skills/x"

    def test_directory_path_unchanged(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/asset-health", ref="main")
        assert skill_directory_path(ref) == "skills/asset-health"

    def test_bare_skill_md_returns_empty(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="SKILL.md", ref=None)
        assert skill_directory_path(ref) == ""

    def test_case_insensitive_skill_md(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/Skill.md", ref=None)
        assert skill_directory_path(ref) == "skills/x"

    def test_does_not_strip_non_skill_md_suffix(self):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/myskill.md", ref=None)
        assert skill_directory_path(ref) == "skills/myskill.md"


class TestFetchRemoteSkillDirectory:
    @patch("abt.adapters.github.client.github_credentials_configured", return_value=True)
    @patch(
        "abt.adapters.github.client.fetch_github_directory",
        return_value={
            "SKILL.md": "---\nname: x\n---\nBody",
            "references/workflows.md": "# Workflows\nStep 1",
            "references/parameters.md": "# Params\nkey: val",
        },
    )
    def test_fetches_full_directory(self, mock_fetch_dir, mock_creds):
        ref = RemoteSkillRef(provider="github", repo="mc/toolkit", path="skills/asset-health/SKILL.md", ref="main")
        result = fetch_remote_skill_directory(ref)
        assert "SKILL.md" in result
        assert "references/workflows.md" in result
        assert "references/parameters.md" in result
        mock_fetch_dir.assert_called_once_with(repo="mc/toolkit", path="skills/asset-health", ref="main")

    @patch("abt.adapters.github.client.github_credentials_configured", return_value=True)
    @patch("abt.adapters.github.client.fetch_github_directory", side_effect=NotADirectoryError("is a file"))
    @patch("abt.adapters.github.client.fetch_github_file", return_value="---\nname: x\n---\nBody")
    def test_falls_back_to_single_file_on_not_a_directory(self, mock_file, mock_dir, mock_creds):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/x/SKILL.md", ref="main")
        result = fetch_remote_skill_directory(ref)
        assert result == {"SKILL.md": "---\nname: x\n---\nBody"}

    def test_mock_env_returns_stub_dict(self, monkeypatch):
        monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")
        ref = RemoteSkillRef(provider="github", repo="a/b", path="skills/x/SKILL.md", ref=None)
        result = fetch_remote_skill_directory(ref)
        assert "SKILL.md" in result
        assert "[MOCK]" in result["SKILL.md"]


class TestMaterializeRemoteSkill:
    def test_writes_single_skill_md(self, tmp_path: Path):
        ref = RemoteSkillRef(provider="github", repo="org/repo", path="skills/myskill/SKILL.md", ref="main")
        files = {"SKILL.md": "---\nname: myskill\n---\nHello"}
        result = materialize_remote_skill(ref, files, target_dir=tmp_path)
        expected = tmp_path / "github" / "org--repo--myskill--main" / "SKILL.md"
        assert result == expected
        assert result.read_text() == "---\nname: myskill\n---\nHello"

    def test_writes_multi_file_skill(self, tmp_path: Path):
        ref = RemoteSkillRef(provider="github", repo="mc/toolkit", path="skills/asset-health/SKILL.md", ref="main")
        files = {
            "SKILL.md": "---\nname: asset-health\n---\nBody",
            "references/workflows.md": "# Workflows",
            "references/parameters.md": "# Parameters",
        }
        result = materialize_remote_skill(ref, files, target_dir=tmp_path)
        slug = slug_from_ref(ref)
        skill_dir = tmp_path / "github" / slug
        assert result == skill_dir / "SKILL.md"
        assert (skill_dir / "SKILL.md").read_text() == "---\nname: asset-health\n---\nBody"
        assert (skill_dir / "references" / "workflows.md").read_text() == "# Workflows"
        assert (skill_dir / "references" / "parameters.md").read_text() == "# Parameters"

    def test_creates_nested_directory_structure(self, tmp_path: Path):
        ref = RemoteSkillRef(provider="github", repo="a/b", path="x/y/SKILL.md", ref=None)
        files = {"SKILL.md": "body", "deep/nested/file.txt": "content"}
        materialize_remote_skill(ref, files, target_dir=tmp_path)
        slug = slug_from_ref(ref)
        assert (tmp_path / "github" / slug / "SKILL.md").exists()
        assert (tmp_path / "github" / slug / "deep" / "nested" / "file.txt").read_text() == "content"
