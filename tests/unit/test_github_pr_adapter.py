"""Unit tests for GitHub PR source provider and exposure dispatcher."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from abt.adapters.github import (
    github_pr_comment_dispatcher,
    github_pr_provider,
    github_pr_thread_key,
)
from abt.core.orchestrator import RunResult
from abt.exposures.dispatcher import build_ad_hoc_exposure

_FAKE_PR = {
    "number": 42,
    "title": "Add widget support",
    "body": "This PR adds the widget feature.",
    "state": "open",
    "user": {"login": "alice"},
    "head": {"ref": "feat/widgets"},
    "base": {"ref": "main"},
    "created_at": "2025-06-01T10:00:00Z",
    "updated_at": "2025-06-02T12:00:00Z",
    "labels": [{"name": "enhancement"}],
    "requested_reviewers": [{"login": "bob"}],
}

_FAKE_FILES = [
    {"filename": "src/widget.py", "status": "added", "additions": 50, "deletions": 0},
    {"filename": "tests/test_widget.py", "status": "added", "additions": 30, "deletions": 0},
]

_FAKE_COMMENTS = [
    {"user": {"login": "bob"}, "created_at": "2025-06-02T09:00:00Z", "body": "LGTM"},
]


def _mock_request(method, url, token, body=None, **kwargs):
    if "/pulls/42" in url and "files" not in url:
        return dict(_FAKE_PR)
    if "/files" in url:
        return list(_FAKE_FILES)
    if "/comments" in url:
        return list(_FAKE_COMMENTS)
    raise RuntimeError(f"Unexpected URL: {url}")


class TestGithubPrProvider:
    def test_basic_fetch(self):
        with patch("abt.adapters.github._github_request", side_effect=_mock_request):
            result = github_pr_provider(
                credentials={"token": "fake"},
                config={"repo": "owner/repo", "pr_number": 42, "include_files": True, "include_comments": True},
            )
        assert "# PR #42: Add widget support" in result
        assert "feat/widgets" in result
        assert "alice" in result
        assert "src/widget.py" in result
        assert "LGTM" in result

    def test_no_files_no_comments(self):
        with patch("abt.adapters.github._github_request", side_effect=_mock_request):
            result = github_pr_provider(
                credentials={"token": "fake"},
                config={"repo": "owner/repo", "pr_number": 42, "include_files": False, "include_comments": False},
            )
        assert "# PR #42" in result
        assert "Changed Files" not in result
        assert "Comments" not in result

    def test_missing_token_raises(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        with pytest.raises(ValueError, match="credentials.github.token|GITHUB_TOKEN"):
            github_pr_provider(credentials={}, config={"repo": "owner/repo", "pr_number": 42})

    def test_invalid_pr_number_raises(self):
        with pytest.raises(ValueError, match="pr_number"):
            github_pr_provider(credentials={"token": "x"}, config={"repo": "owner/repo", "pr_number": "abc"})

    def test_invalid_repo_raises(self):
        with pytest.raises(ValueError, match="owner"):
            github_pr_provider(credentials={"token": "x"}, config={"repo": "noslash", "pr_number": 1})


class TestGithubPrThreadKey:
    def test_valid(self):
        assert (
            github_pr_thread_key(credentials={}, config={"repo": "owner/repo", "pr_number": 42})
            == "github:owner/repo#42"
        )

    def test_missing_pr_number(self):
        assert github_pr_thread_key(credentials={}, config={"repo": "owner/repo", "pr_number": ""}) is None

    def test_missing_repo(self):
        assert github_pr_thread_key(credentials={}, config={"repo": "", "pr_number": 1}) is None

    def test_invalid_pr_number(self):
        assert github_pr_thread_key(credentials={}, config={"repo": "owner/repo", "pr_number": "abc"}) is None


class TestGithubPrCommentDispatcher:
    def test_posts_comment(self):
        posted = {}

        def _mock_post(method, url, token, body=None, **kwargs):
            posted["url"] = url
            posted["body"] = body
            return {"id": 1}

        result = RunResult(text="Great PR!", ok=True)
        with patch("abt.adapters.github._github_request", side_effect=_mock_post):
            github_pr_comment_dispatcher(
                result=result,
                config={"repo": "owner/repo", "pr_number": 42},
                credentials={"token": "fake"},
            )
        assert "/repos/owner/repo/issues/42/comments" in posted["url"]
        assert posted["body"]["body"] == "Great PR!"

    def test_missing_token_raises(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        result = RunResult(text="x", ok=True)
        with pytest.raises(ValueError, match="credentials.github.token|GITHUB_TOKEN"):
            github_pr_comment_dispatcher(result=result, config={"repo": "owner/repo", "pr_number": 1}, credentials={})


class TestAdHocExposureParsing:
    def test_github_pr_comment_adhoc(self):
        e = build_ad_hoc_exposure("github_pr_comment:owner/repo#123")
        assert e.type == "github_pr_comment"
        assert e.config == {"repo": "owner/repo", "pr_number": 123}
        assert e.credentials_ns == "github"

    def test_invalid_format_raises(self):
        with pytest.raises(ValueError):
            build_ad_hoc_exposure("github_pr_comment:no-hash-here")

    def test_non_integer_pr_raises(self):
        with pytest.raises(ValueError, match="integer"):
            build_ad_hoc_exposure("github_pr_comment:owner/repo#abc")
