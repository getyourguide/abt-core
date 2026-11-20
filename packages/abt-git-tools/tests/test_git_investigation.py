"""Tests for the read-only git investigation tools."""

from __future__ import annotations

from unittest.mock import MagicMock, patch


class TestFileReadPaging:
    """``start_line`` is the only way past a truncation boundary.

    A truncated read always returns the head of the file, so re-reading without an offset
    returns the same clipped text — the agent has no way to see what it lost.
    """

    def _command_for(self, **kwargs: object) -> str:
        from tools.git_investigation import git_file_read

        with patch("tools.git_investigation.run_in_repo", return_value="") as mock_run:
            git_file_read.invoke({"repo_name": "acme___repo", "path": "modules/main.tf", **kwargs})
        return str(mock_run.call_args_list[0].args[1])

    def test_no_args_reads_whole_file(self) -> None:
        assert self._command_for() == "cat modules/main.tf"

    def test_lines_only_uses_head(self) -> None:
        assert self._command_for(lines=20) == "head -n 20 modules/main.tf"

    def test_start_line_only_reads_to_end_of_file(self) -> None:
        assert self._command_for(start_line=181) == "sed -n '181,$p' modules/main.tf"

    def test_start_line_with_lines_reads_a_bounded_range(self) -> None:
        assert self._command_for(start_line=181, lines=80) == "sed -n 181,260p modules/main.tf"

    def test_generated_sed_commands_pass_the_injection_guard(self) -> None:
        """The sed script is built by us, but still has to clear the same allowlist/denylist."""
        from abt.packages.tool_exec import _DEFAULT_ALLOWED, validate_command

        for kwargs in ({"start_line": 181}, {"start_line": 181, "lines": 80}, {"lines": 20}, {}):
            command = self._command_for(**kwargs)
            assert validate_command(command, _DEFAULT_ALLOWED) is None, command


class TestFileReadNegativeArgs:
    """Negative values are refused: clamped, they would return a plausible but wrong slice."""

    def _invoke(self, **kwargs: object) -> tuple[str, MagicMock]:
        from tools.git_investigation import git_file_read

        with patch("tools.git_investigation.run_in_repo", return_value="") as mock_run:
            out = git_file_read.invoke({"repo_name": "acme___repo", "path": "main.tf", **kwargs})
        return out, mock_run

    def test_negative_values_are_an_error_and_run_nothing(self) -> None:
        for kwargs in (
            {"lines": -5},
            {"start_line": 181, "lines": -5},
            {"start_line": -3},
            {"start_line": -3, "lines": -9},
        ):
            out, mock_run = self._invoke(**kwargs)
            assert out.startswith("[ERROR] lines and start_line must be 0 or more")
            mock_run.assert_not_called()


class TestOptionLikeRefs:
    """A model-supplied ref must never reach git as an option (``--output=/tmp/pwn``)."""

    def test_diff_and_show_reject_option_like_refs(self) -> None:
        from tools.git_investigation import git_diff, git_show

        with patch("tools.git_investigation.run_in_repo") as mock_run:
            for tool_fn in (git_diff, git_show):
                out = tool_fn.invoke({"repo_name": "acme___repo", "ref": "--output=/tmp/pwn"})
                assert out.startswith("[INVALID]")
        mock_run.assert_not_called()

    def test_create_branch_rejects_option_like_name(self) -> None:
        from tools.git_write import git_create_branch

        with patch("tools.git_write.run_in_repo") as mock_run:
            out = git_create_branch.invoke({"repo_name": "acme___repo", "branch": "--orphan=x"})
        assert out.startswith("[INVALID]")
        mock_run.assert_not_called()
