"""Unit tests for the ``package_abt_core_incompatible`` doctor rule."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts.models import SCHEMA_VERSION, AgentResource, ManifestMetadata, WritableManifest
from abt.doctor.extended_rules import rule_package_abt_core_incompatible
from abt.doctor.registry import DoctorRuleContext


def _install_fake_package(project_root: Path, *, requires_abt_core: str | None) -> None:
    pkg_dir = project_root / ".abt_packages" / "demo-tools"
    pkg_dir.mkdir(parents=True)
    manifest: dict[str, object] = {"name": "demo-tools", "shorthand": "demo"}
    if requires_abt_core is not None:
        manifest["requires-abt-core"] = requires_abt_core
    (pkg_dir / "abt_package.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")


def _ar(*, tools: list[str]) -> AgentResource:
    return AgentResource(
        unique_id="agent.t.demo",
        name="demo",
        description="A sufficiently long description for tests.",
        system_prompt="You are helpful. Return your final answer when done.",
        source_path="agents/demo.md",
        tools=tools,
    )


def _ctx(project_root: Path) -> DoctorRuleContext:
    manifest = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            schema_version=SCHEMA_VERSION,
            generated_at="2020-01-01T00:00:00+00:00",
            invocation_id="00000000-0000-0000-0000-000000000000",
            project_name="t",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        workflows={},
    )
    return DoctorRuleContext(project_root=project_root, manifest=manifest, max_delegation_depth=3)


def test_no_finding_when_requires_abt_core_absent(tmp_path: Path) -> None:
    _install_fake_package(tmp_path, requires_abt_core=None)
    resource = _ar(tools=["demo__search"])
    assert rule_package_abt_core_incompatible(resource, _ctx(tmp_path)) == []


def test_no_finding_when_compatible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.packages.spec.installed_abt_core_version", lambda: "0.11.2")
    _install_fake_package(tmp_path, requires_abt_core=">=0.11,<1.0.0")
    resource = _ar(tools=["demo__search"])
    assert rule_package_abt_core_incompatible(resource, _ctx(tmp_path)) == []


def test_finding_when_incompatible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.packages.spec.installed_abt_core_version", lambda: "0.10.0")
    _install_fake_package(tmp_path, requires_abt_core=">=0.11,<1.0.0")
    resource = _ar(tools=["demo__search"])
    findings = rule_package_abt_core_incompatible(resource, _ctx(tmp_path))
    assert len(findings) == 1
    assert findings[0].severity == "error"
    assert findings[0].rule == "package_abt_core_incompatible"
    assert "demo-tools" in findings[0].message
    assert "0.10.0" in findings[0].message


def test_no_finding_when_agent_does_not_use_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.packages.spec.installed_abt_core_version", lambda: "0.10.0")
    _install_fake_package(tmp_path, requires_abt_core=">=0.11,<1.0.0")
    resource = _ar(tools=["unrelated_tool"])
    assert rule_package_abt_core_incompatible(resource, _ctx(tmp_path)) == []
