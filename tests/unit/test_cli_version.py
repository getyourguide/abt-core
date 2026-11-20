from __future__ import annotations

import importlib.metadata

from click.testing import CliRunner

from abt.cli import _cli


def test_version_flag_prints_installed_version():
    result = CliRunner().invoke(_cli, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"abt, version {importlib.metadata.version('abt-core')}"
