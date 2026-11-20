"""Tests for abt.testing.loader."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.testing.loader import load_singular_tests, load_test_suites


def test_load_test_suites_parses_yaml(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "a.yaml").write_text(
        "agents:\n  - agent: my_agent\n    tests:\n      - name: t1\n        prompt: hi\n        says: [c]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(d)
    assert len(suites) == 1
    assert suites[0].agent == "my_agent"
    assert suites[0].tests[0].name == "t1"


def test_load_test_suites_multiple_agents_one_file(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "multi.yaml").write_text(
        "agents:\n"
        "  - agent: a1\n"
        "    tests:\n"
        "      - name: t1\n"
        "        prompt: p1\n"
        "        says: [c1]\n"
        "  - agent: a2\n"
        "    tests:\n"
        "      - name: t2\n"
        "        prompt: p2\n"
        "        says: [c2]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(d)
    assert len(suites) == 2
    assert {s.agent for s in suites} == {"a1", "a2"}


def test_load_test_suites_agent_filter_set(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "x.yaml").write_text(
        "agents:\n"
        "  - agent: a1\n"
        "    tests:\n"
        "      - name: t\n"
        "        prompt: p\n"
        "        says: [c]\n"
        "  - agent: a2\n"
        "    tests:\n"
        "      - name: t\n"
        "        prompt: p\n"
        "        says: [c]\n",
        encoding="utf-8",
    )
    assert len(load_test_suites(d, agent_filter={"a1"})) == 1
    assert len(load_test_suites(d, agent_filter={"a1", "a2"})) == 2
    assert load_test_suites(d, agent_filter={"other"}) == []


def test_load_test_suites_missing_dir() -> None:
    assert load_test_suites(Path("/nonexistent/path/xyz")) == []


def test_load_test_suites_invalid_yaml_raises(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "bad.yaml").write_text("{ invalid", encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        load_test_suites(d)
    assert "bad.yaml" in str(exc.value)


def test_load_test_suites_nested_directories(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    nested = d / "domain" / "deep" / "sub"
    nested.mkdir(parents=True)
    (nested / "suite.yaml").write_text(
        "agents:\n  - agent: nested_agent\n    tests:\n      - name: t1\n        prompt: p\n        says: [c]\n",
        encoding="utf-8",
    )
    (d / "top.yaml").write_text(
        "agents:\n  - agent: top_agent\n    tests:\n      - name: t2\n        prompt: p\n        says: [c]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(d)
    assert len(suites) == 2
    assert {s.agent for s in suites} == {"nested_agent", "top_agent"}


def test_load_test_suites_old_format_raises(tmp_path: Path) -> None:
    """The old flat format (agent: + tests: at root) should be rejected."""
    d = tmp_path / "tests"
    d.mkdir()
    (d / "old.yaml").write_text(
        "agent: hello\ntests:\n  - name: t\n    prompt: p\n    says: [c]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid test file"):
        load_test_suites(d)


def test_load_test_suites_includes_agents_schema_files(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "schema.yaml").write_text(
        "agents:\n  - name: model_leaf\n    tests:\n      - name: t_schema\n        prompt: p\n        says: [c]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(tests_dir, agents_dir=agents_dir)
    assert len(suites) == 1
    assert suites[0].agent == "model_leaf"


def test_load_test_suites_duplicate_case_across_sources_raises(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (tests_dir / "a.yaml").write_text(
        "agents:\n  - agent: model_leaf\n    tests:\n      - name: duplicate\n        prompt: p\n        says: [c]\n",
        encoding="utf-8",
    )
    (agents_dir / "schema.yaml").write_text(
        "agents:\n  - name: model_leaf\n    tests:\n      - name: duplicate\n        prompt: p2\n        says: [c2]\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate test case"):
        load_test_suites(tests_dir, agents_dir=agents_dir)


def test_load_test_suites_rejects_invalid_root_without_agents_or_singular(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "bad.yaml").write_text("only_other: true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected top-level 'agents:'"):
        load_test_suites(d)


def test_load_singular_tests_rejects_multiple_top_level_keys(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "multi.yaml").write_text(
        "comparison:\n  name: x\n  prompt: p\n  agents: []\n  says: [c]\n"
        "conversation:\n  name: y\n  agent: a\n  turns: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exactly one singular key"):
        load_singular_tests(d)


def test_load_test_suites_filters_cases_by_test_name(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "x.yaml").write_text(
        "agents:\n"
        "  - agent: a1\n"
        "    tests:\n"
        "      - name: keep_me\n"
        "        prompt: p\n"
        "        says: [c]\n"
        "      - name: drop_me\n"
        "        prompt: p2\n"
        "        says: [c2]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(d, test_name="keep_me")
    assert len(suites) == 1
    assert suites[0].agent == "a1"
    assert [t.name for t in suites[0].tests] == ["keep_me"]


def test_load_test_suites_test_name_skips_suite_with_no_match(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "x.yaml").write_text(
        "agents:\n  - agent: a1\n    tests:\n      - name: only_case\n        prompt: p\n        says: [c]\n",
        encoding="utf-8",
    )
    assert load_test_suites(d, test_name="nope") == []


def test_load_test_suites_test_name_with_agent_filter(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "x.yaml").write_text(
        "agents:\n"
        "  - agent: a1\n"
        "    tests:\n"
        "      - name: t\n"
        "        prompt: p\n"
        "        says: [c]\n"
        "  - agent: a2\n"
        "    tests:\n"
        "      - name: t\n"
        "        prompt: p\n"
        "        says: [c]\n",
        encoding="utf-8",
    )
    suites = load_test_suites(d, agent_filter={"a2"}, test_name="t")
    assert len(suites) == 1
    assert suites[0].agent == "a2"


def test_load_singular_tests_filters_by_comparison_name(tmp_path: Path) -> None:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "c1.yaml").write_text(
        "comparison:\n  name: alpha\n  prompt: hi\n  agents:\n    - agent: x\n    - agent: x2\n  says: [best]\n",
        encoding="utf-8",
    )
    (d / "c2.yaml").write_text(
        "comparison:\n  name: beta\n  prompt: hi\n  agents:\n    - agent: y\n    - agent: y2\n  says: [best]\n",
        encoding="utf-8",
    )
    loaded = load_singular_tests(d, test_name="beta")
    assert len(loaded) == 1
    assert str(getattr(loaded[0].spec, "name", "")) == "beta"


def test_load_singular_tests_test_name_bypasses_agent_filter(tmp_path: Path) -> None:
    """Named singular test loads even when agent_filter is not a superset of related agents."""
    d = tmp_path / "tests"
    d.mkdir()
    (d / "compare.yaml").write_text(
        "comparison:\n  name: cmp\n  prompt: hi\n  agents:\n    - agent: a1\n    - agent: a2\n  says: [best]\n",
        encoding="utf-8",
    )
    assert load_singular_tests(d, agent_filter={"a2"}) == []
    by_name = load_singular_tests(d, agent_filter={"a2"}, test_name="cmp")
    assert len(by_name) == 1


def test_load_singular_tests_filters_by_agent(tmp_path: Path) -> None:
    """A singular test is included only when ALL its agents are in the filter.

    This ensures that when ``abt test -a leaf`` compiles only ``leaf``, a
    comparison test that also references ``other-agent`` is excluded (the run
    would fail anyway because ``other-agent`` is not in the compiled manifest).
    """
    d = tmp_path / "tests"
    d.mkdir()
    (d / "compare.yaml").write_text(
        "comparison:\n  name: cmp\n  prompt: hi\n  agents:\n    - agent: a1\n    - agent: a2\n  says: [best]\n",
        encoding="utf-8",
    )
    all_specs = load_singular_tests(d)
    assert len(all_specs) == 1
    # Partial match — only a2, but a1 is also required → excluded
    filtered_partial = load_singular_tests(d, agent_filter={"a2"})
    assert filtered_partial == []
    # Both agents in filter → included
    filtered_both = load_singular_tests(d, agent_filter={"a1", "a2"})
    assert len(filtered_both) == 1
    # Neither agent → excluded
    filtered_none = load_singular_tests(d, agent_filter={"other"})
    assert filtered_none == []
