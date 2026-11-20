"""``abt init`` projects are the project's golden standard: ``abt doctor`` must have nothing to say about them."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import orjson
import pytest
from click.testing import CliRunner

from abt.cli import _cli


@pytest.fixture(autouse=True)
def _isolate_process_state() -> Iterator[None]:
    """Undo what a real ``abt doctor`` bootstrap leaves behind in the test process.

    It publishes the ABT_* directories and the profile's AWS_PROFILE into ``os.environ`` (``monkeypatch``
    only undoes what it set itself) and reconfigures the root logger with ``basicConfig(force=True)``, so
    ``--final-response`` leaves it at ERROR. Both would otherwise leak into every later test in the process.
    """
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        with patch.dict(os.environ):
            yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


def _init_then_doctor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *init_args: str) -> dict:
    # Compile resolves ``env_var(...)`` in the generated profile; placeholders are enough, nothing calls a model.
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(var, "placeholder")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    # The scaffold must be clean when its provider extra is installed; CI installs only some extras, and the
    # missing-extra finding has its own tests (test_extras.py).
    monkeypatch.setattr("abt.infra.extras._is_installed", lambda _package: True)
    runner = CliRunner()
    init = runner.invoke(_cli, ["init", "starter", "--project-root", str(tmp_path), "--no-input", *init_args])
    assert init.exit_code == 0, init.output
    doctor = runner.invoke(
        _cli, ["doctor", "--project-root", str(tmp_path / "starter"), "--format", "json", "--final-response"]
    )
    assert doctor.exit_code == 0, doctor.output
    return orjson.loads(doctor.stdout[doctor.stdout.index("{") :])


@pytest.mark.parametrize("provider", ["anthropic", "openai", "bedrock"])
@pytest.mark.parametrize("template", ["basic", "intermediate", "advanced"])
def test_every_template_and_provider_scaffolds_a_doctor_clean_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str, provider: str
) -> None:
    report = _init_then_doctor(tmp_path, monkeypatch, "--template", template, "--provider", provider)
    assert report["findings"] == []
    assert report["agents_checked"] >= 1


@pytest.mark.parametrize(
    "extra",
    [
        ("--no-tests",),
        ("--with-handlers",),
        ("--template", "basic", "--init-provider", "source"),
        ("--template", "basic", "--init-provider", "exposure"),
        ("--template", "basic", "--init-provider", "context"),
    ],
)
def test_init_options_scaffold_a_doctor_clean_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: tuple[str, ...]
) -> None:
    report = _init_then_doctor(tmp_path, monkeypatch, "--provider", "anthropic", *extra)
    assert report["findings"] == []
