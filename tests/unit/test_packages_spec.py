"""Tests for abt_packages.yml parsing."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.packages.errors import IncompatibleAbtCoreVersion
from abt.packages.spec import (
    check_requires_abt_core,
    load_abt_packages_spec,
    load_package_manifest,
    package_python_id,
)


def test_load_abt_packages_spec_empty(tmp_path: Path) -> None:
    assert load_abt_packages_spec(tmp_path) == []


def test_load_abt_packages_spec_git_and_local(tmp_path: Path) -> None:
    (tmp_path / "abt_packages.yml").write_text(
        yaml.safe_dump(
            {
                "packages": [
                    {"git": "https://example.com/pkg.git", "revision": "v1"},
                    {"local": "../shared"},
                ]
            }
        ),
        encoding="utf-8",
    )
    decls = load_abt_packages_spec(tmp_path)
    assert len(decls) == 2
    assert decls[0].kind == "git"
    assert decls[0].git_url == "https://example.com/pkg.git"
    assert decls[0].revision == "v1"
    assert decls[1].kind == "local"
    assert decls[1].local_path == "../shared"


def test_load_abt_packages_spec_invalid_yaml_raises(tmp_path: Path) -> None:
    (tmp_path / "abt_packages.yml").write_text("{ bad", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid YAML"):
        load_abt_packages_spec(tmp_path)


def test_package_python_id() -> None:
    assert package_python_id("incident-toolkit") == "incident_toolkit"


def test_load_package_manifest_missing_returns_empty(tmp_path: Path) -> None:
    assert load_package_manifest(tmp_path) == {}


def test_load_package_manifest_reads_yaml(tmp_path: Path) -> None:
    (tmp_path / "abt_package.yaml").write_text("name: demo_pkg\nversion: 1\n", encoding="utf-8")
    assert load_package_manifest(tmp_path) == {"name": "demo_pkg", "version": 1}


def test_load_package_manifest_invalid_yaml_raises(tmp_path: Path) -> None:
    (tmp_path / "abt_package.yml").write_text("{ bad", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid YAML in package manifest"):
        load_package_manifest(tmp_path)


def test_load_package_manifest_non_dict_treated_as_empty(tmp_path: Path) -> None:
    (tmp_path / "abt_package.yaml").write_text("[1, 2]\n", encoding="utf-8")
    assert load_package_manifest(tmp_path) == {}


def test_check_requires_abt_core_blank_spec_always_ok() -> None:
    check_requires_abt_core(None, label="pkg", installed_version="0.1.0")
    check_requires_abt_core("", label="pkg", installed_version="0.1.0")


def test_check_requires_abt_core_satisfied() -> None:
    check_requires_abt_core(">=0.11,<1.0.0", label="pkg", installed_version="0.11.2")


def test_check_requires_abt_core_unsatisfied_raises() -> None:
    with pytest.raises(IncompatibleAbtCoreVersion, match=r"requires abt-core >=0\.11,<1\.0\.0"):
        check_requires_abt_core(">=0.11,<1.0.0", label="pkg", installed_version="0.10.0")


def test_check_requires_abt_core_invalid_specifier_raises() -> None:
    with pytest.raises(ValueError, match="invalid requires-abt-core"):
        check_requires_abt_core("not-a-specifier!!", label="pkg", installed_version="0.11.2")


def test_check_requires_abt_core_skips_when_installed_version_unknown() -> None:
    check_requires_abt_core(">=0.11,<1.0.0", label="pkg", installed_version="0.0.0")


def _spec_with(tmp_path: Path, **entry: str) -> list:
    (tmp_path / "abt_packages.yml").write_text(yaml.safe_dump({"packages": [entry]}), encoding="utf-8")
    return load_abt_packages_spec(tmp_path)


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/pkg.git",
        "ssh://git@github.com/acme/pkg.git",
        "git://example.com/acme/pkg.git",
        "git@github.com:acme/pkg.git",
    ],
)
def test_git_urls_over_https_ssh_and_git_are_accepted(tmp_path: Path, url: str) -> None:
    assert _spec_with(tmp_path, git=url)[0].git_url == url


@pytest.mark.parametrize(
    "url",
    [
        "--upload-pack=touch /tmp/x",
        "-oProxyCommand=id@host:path",
        "file:///tmp/repo",
        "/tmp/repo",
        "../repo",
        "http://example.com/pkg.git",
        "ext::sh -c id",
        "https://example.com/a b.git",
    ],
)
def test_git_urls_that_are_options_or_local_are_rejected(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValueError, match="Invalid git URL"):
        _spec_with(tmp_path, git=url)


@pytest.mark.parametrize("url", ["git@github.com:acme/pkg.git\n", "-u@host:path", "git@host:path\x00", "git@host:a\tb"])
def test_scp_style_git_urls_with_a_newline_control_character_or_leading_dash_are_rejected(url: str) -> None:
    from abt.packages.spec import validate_git_url

    with pytest.raises(ValueError, match="Invalid git URL"):
        validate_git_url(url)


@pytest.mark.parametrize("revision", ["--upload-pack=touch /tmp/x", "-n", "main branch", "v1\n--x"])
def test_revisions_that_git_would_read_as_options_are_rejected(tmp_path: Path, revision: str) -> None:
    with pytest.raises(ValueError, match="Invalid revision"):
        _spec_with(tmp_path, git="https://example.com/pkg.git", revision=revision)


@pytest.mark.parametrize("revision", ["main", "v1.2.3", "feature/x", "0a1b2c3d4e5f"])
def test_ordinary_revisions_are_accepted(tmp_path: Path, revision: str) -> None:
    assert _spec_with(tmp_path, git="https://example.com/pkg.git", revision=revision)[0].revision == revision
