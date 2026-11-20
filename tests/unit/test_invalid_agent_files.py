"""An agent file that cannot become a valid agent fails compile, naming every such file and why."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.exceptions import ManifestError

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_VALID = "---\nname: ok\ndescription: A sufficiently long description.\n---\n\nBody."


def _project(tmp_path: Path, **agents: str) -> Path:
    (tmp_path / "agents").mkdir()
    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    for filename, text in agents.items():
        (tmp_path / "agents" / filename).write_text(text, encoding="utf-8")
    return tmp_path


def test_agent_without_description_fails_before_a_workflow_trips_over_it(tmp_path: Path) -> None:
    root = _project(tmp_path, **{"investigator.md": "---\nname: investigator\n---\nhi\n"})
    (root / "workflows").mkdir()
    (root / "workflows" / "investigate.yaml").write_text("name: investigate\nsteps: [investigator]\n", encoding="utf-8")

    with pytest.raises(ManifestError, match=r"agents/investigator\.md: missing or empty 'description' field"):
        compile_manifest(root, use_partial_parse=False)


def test_a_field_that_fails_validation_fails_compile(tmp_path: Path) -> None:
    root = _project(
        tmp_path, **{"ok.md": _VALID, "bad.md": "---\ndescription: Bad access.\naccess: bogus\n---\n\nBody."}
    )

    with pytest.raises(ManifestError, match=r"agents/bad\.md: access: .*must be one of") as exc:
        compile_manifest(root, use_partial_parse=False)

    assert exc.value.code == "E_AGENT_VALIDATION"


def test_every_invalid_file_is_named_in_one_error(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        **{
            "ok.md": _VALID,
            "no_desc.md": "---\nname: no_desc\n---\nhi\n",
            "bad_key.md": "---\ndescription: Typo.\ntols: [x]\n---\n\nBody.",
        },
    )

    with pytest.raises(ManifestError) as exc:
        compile_manifest(root, use_partial_parse=False)

    message = str(exc.value)
    assert message.startswith("Invalid agent files:")
    assert "agents/no_desc.md" in message and "agents/bad_key.md" in message
    assert "agents/ok.md" not in message


def test_a_broken_python_agent_fails_with_a_project_relative_one_line_reason(tmp_path: Path) -> None:
    root = _project(tmp_path, **{"ok.md": _VALID, "broken.py": 'raise RuntimeError("boom")\n'})

    with pytest.raises(ManifestError) as exc:
        compile_manifest(root, use_partial_parse=False)

    lines = str(exc.value).splitlines()
    assert lines[0] == "Invalid agent file:"
    assert len(lines) == 2 and lines[1].startswith("  - agents/broken.py: ")
    assert str(tmp_path) not in str(exc.value)


def test_a_typo_in_the_doctor_block_fails_compile(tmp_path: Path) -> None:
    root = _project(
        tmp_path,
        **{
            "bad.md": "---\nname: bad\ndescription: A sufficiently long description.\ndoctor:\n  disabel: [x]\n---\n\nBody."
        },
    )

    with pytest.raises(ManifestError, match=r"agents/bad\.md"):
        compile_manifest(root, use_partial_parse=False)


def test_a_markdown_file_without_frontmatter_is_not_an_agent(tmp_path: Path) -> None:
    root = _project(tmp_path, **{"ok.md": _VALID, "NOTES.md": "# Notes for humans\n"})

    assert set(compile_manifest(root, use_partial_parse=False).agents) == {"ok"}


def test_a_misspelt_description_key_is_suggested(tmp_path: Path) -> None:
    root = _project(tmp_path, **{"bad.md": "---\ndescripton: Misspelt.\n---\n\nBody."})

    with pytest.raises(
        ManifestError,
        match=r"agents/bad\.md: missing or empty 'description' field; unknown frontmatter key 'descripton' "
        r"\(did you mean 'description'\?\)",
    ):
        compile_manifest(root, use_partial_parse=False)
