"""A required ``var()`` nobody supplied is reported as one actionable error, never a traceback."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


def _project(root: Path) -> Path:
    (root / "agents").mkdir(parents=True)
    (root / "agents" / "a.md").write_text("---\ndescription: d\n---\nhi\n", encoding="utf-8")
    (root / "exposures").mkdir()
    (root / "exposures" / "mail.yaml").write_text(
        "name: mail\ntype: email\nconfig:\n  to: \"{{ var('recipient_email') }}\"\n", encoding="utf-8"
    )
    (root / "workflows").mkdir()
    (root / "workflows" / "p.yaml").write_text("name: p\nsteps: [a, mail]\n", encoding="utf-8")
    return root


def test_exposure_var_without_value_fails_compile_with_the_missing_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"Missing required template variable\(s\) 'recipient_email'"):
        compile_manifest(_project(tmp_path / "p"), use_partial_parse=False)


def test_missing_var_names_the_file_that_uses_it(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"'recipient_email' \(used in exposures/mail\.yaml\)"):
        compile_manifest(_project(tmp_path / "p"), use_partial_parse=False)


def test_missing_var_in_an_agent_names_the_agent_file_on_a_selective_compile(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    (root / "agents" / "a.md").write_text("---\ndescription: d\n---\nhi {{ var('who') }}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"'who' \(used in agents/a\.md\)"):
        compile_manifest(root, compile_selector="a", use_partial_parse=False)


@pytest.mark.parametrize(
    ("relative", "content", "expected"),
    [
        ("agents/a.md", "---\ndescription: d\n---\nbroken {{ var('x' }}\n", "agents/a.md"),
        ("prompts/p.md", "broken {{ var('x' }}\n", "prompts/p.md"),
        ("context/c.md", "broken {{ var('x' }}\n", "context/c.md"),
        (
            "sources/s.yaml",
            "name: s\ntype: static_text\nrequires_credentials: false\nconfig:\n  text: \"{{ var('x' }}\"\n",
            "sources/s.yaml",
        ),
    ],
)
def test_jinja_syntax_error_names_the_file(tmp_path: Path, relative: str, content: str, expected: str) -> None:
    root = _project(tmp_path / "p")
    (root / "exposures" / "mail.yaml").unlink()
    (root / "workflows" / "p.yaml").unlink()
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    if relative.startswith("context/"):
        (root / "agents" / "a.md").write_text("---\ndescription: d\n---\n{{ context.local('c') }}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=rf"^{expected}: Invalid Jinja in template: unexpected '\}}'"):
        compile_manifest(root, use_partial_parse=False)


def test_more_than_three_files_using_a_var_say_how_many_are_left_out(tmp_path: Path) -> None:
    root = _project(tmp_path / "p")
    (root / "exposures" / "mail.yaml").unlink()
    (root / "workflows" / "p.yaml").write_text("name: p\nsteps: [a]\n", encoding="utf-8")
    (root / "prompts").mkdir()
    for i in range(5):
        (root / "prompts" / f"p{i}.md").write_text("{{ var('shared') }}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"'shared' \(used in .*and 2 more\)"):
        compile_manifest(root, use_partial_parse=False)


def test_the_syntax_error_is_placed_in_the_file_whose_message_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.artifacts.compile_workflow import template_sources
    from abt.context.jinja_refs import INVALID_JINJA_PREFIX, jinja_syntax_error

    first, second = "{{ var('x' }}", "{% if %}"
    reason = jinja_syntax_error(second)
    assert reason is not None
    assert reason != jinja_syntax_error(first)
    monkeypatch.setattr(template_sources, "template_texts", lambda discovery, root: [("a.md", first), ("b.md", second)])
    with pytest.raises(ValueError, match=r"^b\.md: Invalid Jinja"):
        template_sources.raise_located_template_error(
            ValueError(f"{INVALID_JINJA_PREFIX}: {reason}"),
            object(),
            Path("."),  # type: ignore[arg-type]
        )
