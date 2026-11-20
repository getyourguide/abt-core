"""Commands that never call a model must not require an unused provider credential.

A whole-project ``abt compile`` already resolves ``credentials:`` best-effort; ``doctor``,
``test --dry-run``, ``docs generate``, ``list`` and ``config show``/``config resolve`` must too.
An unset ``env:`` entry still fails them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.cli import _cli

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_UNSET = "PR_NO_KEY_UNSET_PROVIDER_KEY"

_STATIC_COMMANDS = [
    ["doctor"],
    ["test", "--dry-run"],
    ["docs", "generate"],
    ["list"],
    ["list", "--agent", "alpha"],
    ["config", "show", "--agent", "alpha"],
    ["config", "resolve"],
]


def _project(root: Path, *, block: str) -> None:
    (root / "abt.yaml").write_text("profile: example\npaths:\n  agents: agents\n  tests: tests\n", encoding="utf-8")
    (root / "profiles.yaml").write_text(
        f"example:\n  target: dev\n  outputs:\n    dev:\n      model_id: anthropic:claude-haiku-4-5\n      {block}\n",
        encoding="utf-8",
    )
    (root / "agents").mkdir()
    (root / "agents" / "alpha.md").write_text("---\ndescription: Alpha agent.\n---\nYou are alpha.\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "alpha.yaml").write_text(
        "agents:\n  - agent: alpha\n    tests:\n      - name: greets\n        prompt: hi\n        contains: [hi]\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("command", _STATIC_COMMANDS, ids=" ".join)
def test_static_command_runs_without_unused_provider_key(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_UNSET, raising=False)
    _project(tmp_path, block=f"credentials:\n        anthropic:\n          api_key: \"{{{{ env_var('{_UNSET}') }}}}\"")

    result = CliRunner().invoke(_cli, [*command, "--project-root", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert _UNSET not in result.output


@pytest.mark.parametrize("command", _STATIC_COMMANDS, ids=" ".join)
def test_static_command_still_requires_unset_env_block_var(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_UNSET, raising=False)
    _project(tmp_path, block=f"env:\n        UNSET_ENV_BLOCK: \"{{{{ env_var('{_UNSET}') }}}}\"")

    result = CliRunner().invoke(_cli, [*command, "--project-root", str(tmp_path)])

    assert result.exit_code != 0
    # ``_cli`` has no top-level error renderer (the ``abt`` entry point does), so the error may be the exception.
    assert _UNSET in f"{result.output}{result.exception}"
