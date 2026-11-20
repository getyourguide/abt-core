"""An agent file whose frontmatter is not valid YAML fails compile with that file's own error."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.exceptions import ManifestError


def test_invalid_frontmatter_yaml_is_the_error_not_a_later_unknown_agent(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "analyst.md").write_text("---\ndescription: d\ntools: [unclosed\n---\nBody.", encoding="utf-8")
    (agents / "reviewer.md").write_text("---\ndescription: d\nsubagents: [analyst]\n---\nBody.", encoding="utf-8")

    with pytest.raises(ManifestError, match=r"agents/analyst\.md: invalid YAML frontmatter") as exc:
        compile_manifest(tmp_path)

    assert exc.value.code == "E_AGENT_FRONTMATTER"
    assert "line 3" in str(exc.value)


def _project(tmp_path: Path) -> Path:
    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    return tmp_path / "agents"


def test_an_agent_file_with_a_byte_order_mark_is_discovered(tmp_path: Path) -> None:
    agents = _project(tmp_path)
    (agents / "bom.md").write_bytes(b"\xef\xbb\xbf---\ndescription: d\n---\nBody.")

    manifest = compile_manifest(tmp_path)

    assert "bom" in manifest.agents


def test_a_file_that_is_not_utf8_is_named_in_the_error(tmp_path: Path) -> None:
    agents = _project(tmp_path)
    (agents / "latin.md").write_bytes("---\ndescription: caf\xe9\n---\nBody.".encode("latin-1"))

    with pytest.raises(ManifestError, match=r"agents/latin\.md: not valid UTF-8") as exc:
        compile_manifest(tmp_path)

    assert exc.value.code == "E_AGENT_VALIDATION"


def test_a_blank_line_before_the_opening_delimiter_is_reported_as_that(tmp_path: Path) -> None:
    agents = _project(tmp_path)
    (agents / "blank.md").write_text("\n---\ndescription: d\n---\nBody.", encoding="utf-8")

    with pytest.raises(ManifestError, match=r"agents/blank\.md: .*opening '---' must be on the first line") as exc:
        compile_manifest(tmp_path)

    assert "missing closing" not in str(exc.value)


def test_a_missing_closing_delimiter_still_says_so(tmp_path: Path) -> None:
    agents = _project(tmp_path)
    (agents / "open.md").write_text("---\ndescription: d\nBody.", encoding="utf-8")

    with pytest.raises(ManifestError, match=r"agents/open\.md: .*missing closing '---'"):
        compile_manifest(tmp_path)
