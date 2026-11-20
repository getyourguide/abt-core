"""`abt watch list` lists workflows that declare a `trigger:` ref, skips the rest."""

from __future__ import annotations

from pathlib import Path

from abt.cli.watch.list import _list_triggers


def _write_agent(root: Path, name: str, body: str) -> None:
    (root / "agents").mkdir(exist_ok=True)
    (root / "agents" / f"{name}.md").write_text(body, encoding="utf-8")


def _write_trigger(root: Path, name: str, body: str) -> None:
    (root / "triggers").mkdir(exist_ok=True)
    (root / "triggers" / f"{name}.yaml").write_text(body, encoding="utf-8")


def _write_workflow(root: Path, name: str, body: str) -> None:
    (root / "workflows").mkdir(exist_ok=True)
    (root / "workflows" / f"{name}.yaml").write_text(body, encoding="utf-8")


def test_lists_triggered_workflows_only(tmp_path, capsys):
    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    _write_trigger(
        tmp_path,
        "listens",
        "name: listens\ntype: slack\nconfig:\n  channel_ids: [C1]\nenabled: true\n",
    )
    _write_agent(tmp_path, "node", "---\ndescription: d\n---\n\nBody\n")
    _write_workflow(tmp_path, "bot", "trigger: listens\nsteps: [node]\n")
    _write_workflow(tmp_path, "silent", "steps: [node]\n")

    code = _list_triggers(str(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "listens" in out and "[slack]" in out and "bot" in out
    assert "silent" not in out


def test_no_triggers(tmp_path, capsys):
    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    _write_agent(tmp_path, "silent", "---\ndescription: d\n---\n\nBody\n")

    code = _list_triggers(str(tmp_path))
    assert code == 0
    assert "No triggers declared" in capsys.readouterr().out


def test_lists_workflow_triggers_too(tmp_path, capsys):
    """`abt watch` fires workflow dispatch — `abt watch list` must show
    ``workflows/*.yaml`` trigger bindings."""
    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    _write_trigger(
        tmp_path,
        "on_flow",
        "name: on_flow\ntype: cron\nconfig:\n  schedule: '0 9 * * *'\nenabled: true\n",
    )
    _write_agent(tmp_path, "node", "---\ndescription: d\n---\n\nBody\n")
    _write_workflow(tmp_path, "flow", "trigger: on_flow\nsteps: [node]\n")

    code = _list_triggers(str(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "workflow flow" in out
    assert "[cron]" in out


def test_lists_workflow_trigger_vars(tmp_path, capsys):
    """A workflow's `trigger:` bound with vars (mapping syntax) must show a `vars:` sub-line —
    regression test: the shown vars must come from the actual binding, not a hardcoded `{}`."""
    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    _write_trigger(
        tmp_path,
        "on_flow",
        "name: on_flow\ntype: cron\nconfig:\n  schedule: '0 9 * * *'\nenabled: true\n",
    )
    _write_agent(tmp_path, "node", "---\ndescription: d\n---\n\nBody\n")
    _write_workflow(
        tmp_path,
        "flow",
        "trigger:\n  on_flow:\n    vars:\n      foo: bar\nsteps: [node]\n",
    )

    code = _list_triggers(str(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "workflow flow" in out
    assert "vars: {'foo': 'bar'}" in out


def test_warns_on_a_same_trigger_name_collision(tmp_path, capsys):
    """Two workflows bound to the same trigger resource is a double-fire risk — this must be
    visible without running a live watch loop."""
    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    _write_trigger(
        tmp_path,
        "shared",
        "name: shared\ntype: cron\nconfig:\n  schedule: '0 9 * * *'\nenabled: true\n",
    )
    _write_agent(tmp_path, "node", "---\ndescription: d\n---\n\nBody\n")
    _write_workflow(tmp_path, "flow", "trigger: shared\nsteps: [node]\n")
    _write_workflow(tmp_path, "other_flow", "trigger: shared\nsteps: [node]\n")

    code = _list_triggers(str(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "shares trigger 'shared' with: other_flow" in out


def test_lists_workflow_whose_edges_name_sources_and_prompts(tmp_path, capsys):
    """Edge topology is compile's job (it knows every source/prompt/exposure); listing must not
    reject a workflow just because a node is not an agent."""
    (tmp_path / "abt.yaml").write_text("name: t\n", encoding="utf-8")
    _write_trigger(tmp_path, "morning", "name: morning\ntype: cron\nconfig:\n  schedule: '0 9 * * *'\nenabled: true\n")
    _write_agent(tmp_path, "digest", "---\ndescription: d\n---\n\nBody\n")
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "notes.yaml").write_text("name: notes\ntype: http\nconfig:\n  url: http://x\n")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "task.md").write_text("Summarise.\n", encoding="utf-8")
    _write_workflow(
        tmp_path,
        "daily",
        "trigger: morning\nedges:\n  - [START, notes]\n  - [notes, task]\n  - [task, digest]\n  - [digest, END]\n",
    )

    code = _list_triggers(str(tmp_path))
    out = capsys.readouterr().out

    assert code == 0
    assert "morning" in out and "daily" in out
