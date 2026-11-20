"""Load ``abt test`` YAML files from disk."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from abt.log import get_logger
from abt.testing.models import TestFile, TestSuite
from abt.testing.schema_loader import load_agent_schemas
from abt.testing.singular import load_singular_test_runners

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class LoadedSingularTest:
    """Parsed singular-test file plus the responsible runner."""

    top_level_key: str
    spec: BaseModel
    runner: Any
    source_path: Path
    related_agents: frozenset[str]


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
    if raw is None:
        raise ValueError(f"Empty or null YAML in {path}")
    if not isinstance(raw, dict):
        raise ValueError(f"Test file root must be a mapping in {path}")
    return raw


def _iter_yaml_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(root.rglob("*.yaml"))


def _suite_keys(suites: list[TestSuite]) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for suite in suites:
        for case in suite.tests:
            keys.add((suite.agent, case.name))
    return keys


def _filter_suite_by_test_name(suite: TestSuite, test_name: str | None) -> TestSuite | None:
    """Return a copy of *suite* with only matching cases, or ``None`` if none match."""
    if test_name is None:
        return suite
    suite_tests = [c for c in suite.tests if c.name == test_name]
    if not suite_tests:
        return None
    return suite.model_copy(update={"tests": suite_tests})


def _related_agents_for_singular(key: str, spec: BaseModel) -> frozenset[str]:
    if key == "comparison":
        arms = getattr(spec, "agents", [])
        return frozenset(getattr(arm, "agent", "").strip() for arm in arms if getattr(arm, "agent", "").strip())
    if key == "conversation":
        agent = str(getattr(spec, "agent", "")).strip()
        return frozenset({agent}) if agent else frozenset()
    # Best-effort fallback for custom plugin specs.
    maybe_agent = str(getattr(spec, "agent", "")).strip()
    if maybe_agent:
        return frozenset({maybe_agent})
    return frozenset()


def load_test_suites(
    tests_dir: Path,
    *,
    agents_dir: Path | None = None,
    agent_filter: set[str] | None = None,
    test_name: str | None = None,
) -> list[TestSuite]:
    """Discover generic suites from ``tests/`` and optional ``agents/*.yaml`` schema files.

    In ``tests/``, files with top-level ``agents:`` are parsed as generic suites.
    Files with singular-test keys are ignored by this function.

    When ``test_name`` is set, only test cases whose ``name`` equals that string are kept;
    suites with no matching cases are omitted. ``agent_filter`` still applies first.
    """
    suites: list[TestSuite] = []
    singular_keys = set(load_singular_test_runners())
    tn = (test_name or "").strip() or None
    for path in _iter_yaml_files(tests_dir):
        raw = _load_yaml_mapping(path)
        if "agents" not in raw:
            if any(key in singular_keys for key in raw.keys()):
                continue
            raise ValueError(f"Invalid test file in {path}: expected top-level 'agents:' or singular test key")
        try:
            test_file = TestFile.model_validate(raw)
        except Exception as exc:
            raise ValueError(f"Invalid test file in {path}: {exc}") from exc
        for suite in test_file.agents:
            if agent_filter is not None and suite.agent not in agent_filter:
                continue
            filtered = _filter_suite_by_test_name(suite, tn)
            if filtered is None:
                continue
            suites.append(filtered)

    if agents_dir is not None:
        schema_data = load_agent_schemas(agents_dir, agent_filter=agent_filter)
        existing = _suite_keys(suites)
        for suite in schema_data.suites:
            filtered = _filter_suite_by_test_name(suite, tn)
            if filtered is None:
                continue
            for case in filtered.tests:
                key = (filtered.agent, case.name)
                if key in existing:
                    raise ValueError(
                        f"Duplicate test case for agent {filtered.agent!r} name {case.name!r} across tests/ and agents/."
                    )
                existing.add(key)
            suites.append(filtered)

    return suites


def load_singular_tests(
    tests_dir: Path,
    *,
    agent_filter: set[str] | None = None,
    test_name: str | None = None,
) -> list[LoadedSingularTest]:
    """Discover singular test files under ``tests/``.

    A singular file has a top-level key registered by a singular-test runner,
    for example ``comparison:`` or ``conversation:``.

    When ``test_name`` is set, only specs whose top-level ``name`` matches are included,
    and the ``agent_filter`` subset check is **not** applied for singulars.
    """
    if not tests_dir.is_dir():
        logger.debug("Tests directory not found: %s", tests_dir)
        return []

    runners = load_singular_test_runners()
    tn = (test_name or "").strip() or None
    out: list[LoadedSingularTest] = []
    for path in _iter_yaml_files(tests_dir):
        raw = _load_yaml_mapping(path)
        match_keys = [key for key in raw.keys() if key in runners]
        if not match_keys:
            continue
        if len(match_keys) > 1:
            raise ValueError(f"Singular test file must declare exactly one singular key in {path}: {match_keys}")
        key = match_keys[0]
        runner = runners[key]
        spec = runner.parse(raw, path)
        related_agents = _related_agents_for_singular(key, spec)
        if tn is not None:
            spec_name = str(getattr(spec, "name", "")).strip()
            if spec_name != tn:
                continue
        elif agent_filter is not None and related_agents and not related_agents.issubset(agent_filter):
            continue
        out.append(
            LoadedSingularTest(
                top_level_key=key,
                spec=spec,
                runner=runner,
                source_path=path,
                related_agents=related_agents,
            )
        )
    return out


__all__ = ["LoadedSingularTest", "load_singular_tests", "load_test_suites"]
