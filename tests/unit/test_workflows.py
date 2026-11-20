"""Tests for the ``workflows/*.yaml`` IR: schema, loader, desugar, validation.

Covers the schema key-set lock, the desugar golden test (sugar and explicit forms must
produce identical canonical IR), and every ``E_WORKFLOW_*`` error.
These tests exercise :mod:`abt.workflows` directly.
"""

from __future__ import annotations

from pathlib import Path

import pydantic
import pytest
import yaml

from abt.exceptions import ManifestError
from abt.runtime.agent_spec import normalize_tags
from abt.workflows import WorkflowResource, discover_workflows, resolve_workflow_node_kinds, validate_workflow
from abt.workflows.desugar import desugar_steps, parse_edges
from abt.workflows.schema import RawWorkflowDef

KNOWN_AGENTS = {"triage", "refund", "escalate", "close-ticket", "detect", "page-oncall", "log-only", "slack-digest"}


def test_normalize_tags_strips_whitespace() -> None:
    assert normalize_tags([" finance ", "tier-1"]) == ["finance", "tier-1"]


def test_normalize_tags_rejects_empty_string() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        normalize_tags([""])


def test_normalize_tags_rejects_non_string() -> None:
    with pytest.raises(ValueError, match="must be a string"):
        normalize_tags([123])  # type: ignore[list-item]


def _write(root: Path, text: str) -> Path:
    """Write a ``workflows:\\n  <name>:\\n    ...`` mapping as one file per workflow
    under ``root/workflows/``. Returns the workflows dir so
    callers can pass it straight to ``discover_workflows(..., workflows_dir=...)``.
    """
    data = yaml.safe_load(text) or {}
    raw_workflows = data.get("workflows", {})
    pdir = root / "workflows"
    pdir.mkdir(exist_ok=True)
    for name, body in raw_workflows.items():
        (pdir / f"{name}.yaml").write_text(yaml.safe_dump(body or {}, sort_keys=False), encoding="utf-8")
    return pdir


def _workflow(name: str, edges, *, max_iterations: int | None = None) -> WorkflowResource:
    return WorkflowResource(
        unique_id=f"workflow.test.{name}",
        name=name,
        edges=tuple(edges),
        max_iterations=max_iterations,
        source_path=f"workflows/{name}.yaml",
    )


def _workflow_from_edges(name: str, raw_edges: list) -> WorkflowResource:
    from abt.workflows.desugar import parse_edges

    return WorkflowResource(
        unique_id=f"workflow.test.{name}",
        name=name,
        edges=tuple(parse_edges(raw_edges, workflow_name=name)),
        source_path="workflows/flow.yaml",
    )


# ---------------------------------------------------------------------------
# Schema — locked at five keys
# ---------------------------------------------------------------------------


def test_raw_workflow_def_key_set_is_locked() -> None:
    """The whole point of ``extra='forbid'``: this file can never accrete new fields.

    ``tags:`` (workflow-level tags) and ``token_budget_scope:`` were added deliberately — every
    other key stays locked out.
    """
    assert set(RawWorkflowDef.model_fields) == {
        "description",
        "trigger",
        "max_iterations",
        "token_budget_scope",
        "steps",
        "edges",
        "tags",
    }


def test_raw_workflow_def_rejects_unknown_key() -> None:
    with pytest.raises(pydantic.ValidationError):
        RawWorkflowDef.model_validate({"steps": ["a"], "routes": []})


def test_raw_workflow_def_trigger_accepts_bare_string() -> None:
    parsed = RawWorkflowDef.model_validate({"trigger": "support_event", "steps": ["a", "b"]})
    assert parsed.trigger is not None
    assert parsed.trigger.ref == "support_event"
    assert parsed.trigger.vars == {}


def test_raw_workflow_def_trigger_accepts_vars_binding() -> None:
    parsed = RawWorkflowDef.model_validate(
        {
            "trigger": {"support_event": {"vars": {"issue_key": "{{ event.issue_key }}"}}},
            "steps": ["a", "b"],
        }
    )
    assert parsed.trigger is not None
    assert parsed.trigger.ref == "support_event"
    assert parsed.trigger.vars == {"issue_key": "{{ event.issue_key }}"}


def test_a_trigger_with_non_mapping_vars_names_the_workflow_file() -> None:
    from abt.workflows import _build_workflow

    with pytest.raises(ManifestError, match=r"workflows/p\.yaml.*vars must be a mapping"):
        _build_workflow(
            "p",
            {"trigger": {"ref": "evt", "vars": 1}, "steps": ["a"]},
            project_name="proj",
            source_path="workflows/p.yaml",
        )


def test_raw_workflow_def_trigger_none_by_default() -> None:
    parsed = RawWorkflowDef.model_validate({"steps": ["a", "b"]})
    assert parsed.trigger is None


def test_raw_workflow_def_tags_default_empty() -> None:
    parsed = RawWorkflowDef.model_validate({"steps": ["a"]})
    assert parsed.tags == []


def test_raw_workflow_def_tags_normalized() -> None:
    parsed = RawWorkflowDef.model_validate({"steps": ["a"], "tags": [" finance ", "tier-1"]})
    assert parsed.tags == ["finance", "tier-1"]


def test_raw_workflow_def_rejects_empty_tag() -> None:
    with pytest.raises(pydantic.ValidationError):
        RawWorkflowDef.model_validate({"steps": ["a"], "tags": [""]})


def test_raw_workflow_def_token_budget_scope_defaults_to_unset() -> None:
    assert RawWorkflowDef.model_validate({"steps": ["a"]}).token_budget_scope is None


@pytest.mark.parametrize("scope", ["run", "thread"])
def test_raw_workflow_def_accepts_token_budget_scope(scope: str) -> None:
    assert RawWorkflowDef.model_validate({"steps": ["a"], "token_budget_scope": scope}).token_budget_scope == scope


def test_raw_workflow_def_rejects_unknown_token_budget_scope() -> None:
    with pytest.raises(pydantic.ValidationError, match="token_budget_scope"):
        RawWorkflowDef.model_validate({"steps": ["a"], "token_budget_scope": "conversation"})


def test_workflow_resource_carries_token_budget_scope(tmp_path: Path) -> None:
    from abt.workflows import discover_workflows

    pdir = tmp_path / "workflows"
    pdir.mkdir()
    (pdir / "p.yaml").write_text("token_budget_scope: thread\nsteps: [a]\n")
    (pdir / "q.yaml").write_text("steps: [a]\n")
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents={"a"}, workflows_dir=pdir)
    assert workflows["p"].token_budget_scope == "thread"
    assert workflows["q"].token_budget_scope is None


def test_workflow_resource_carries_tags(tmp_path: Path) -> None:
    from abt.workflows import discover_workflows

    pdir = tmp_path / "workflows"
    pdir.mkdir()
    (pdir / "p.yaml").write_text("tags: [finance, tier-1]\nsteps: [a]\n")
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents={"a"}, workflows_dir=pdir)
    assert workflows["p"].tags == ("finance", "tier-1")


def test_workflow_resource_tags_default_empty(tmp_path: Path) -> None:
    from abt.workflows import discover_workflows

    pdir = tmp_path / "workflows"
    pdir.mkdir()
    (pdir / "p.yaml").write_text("steps: [a]\n")
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents={"a"}, workflows_dir=pdir)
    assert workflows["p"].tags == ()


# ---------------------------------------------------------------------------
# Desugar golden test: sugar and explicit forms must be byte-identical IR.
# ---------------------------------------------------------------------------


def test_desugar_steps_matches_hand_written_edges() -> None:
    sugar = desugar_steps(["triage", "close-ticket"], workflow_name="p")
    explicit = parse_edges(
        [["START", "triage"], ["triage", "close-ticket"], ["close-ticket", "END"]],
        workflow_name="p",
    )
    assert sugar == explicit


def test_desugar_when_cases_matches_hand_written_conditions() -> None:
    sugar = parse_edges(
        [
            ["START", "triage"],
            {
                "from": "triage",
                "when": "{{ output.route }}",
                "cases": {"refund": "refund", "escalate": "escalate"},
                "default": "escalate",
            },
        ],
        workflow_name="support_ticket",
    )
    explicit = parse_edges(
        [
            ["START", "triage"],
            {
                "from": "triage",
                "conditions": [
                    {"field": "route", "op": "eq", "value": "refund", "to": "refund"},
                    {"field": "route", "op": "eq", "value": "escalate", "to": "escalate"},
                ],
                "default": "escalate",
            },
        ],
        workflow_name="support_ticket",
    )
    assert sugar == explicit


def test_desugar_when_cases_with_response_target() -> None:
    sugar = parse_edges(
        [
            {
                "from": "classify",
                "when": "{{ output.route }}",
                "cases": {"spam": {"respond": "ignored"}},
                "default": "escalate",
            },
        ],
        workflow_name="p",
    )
    (edge,) = sugar
    assert edge.conditions[0].target.response == "ignored"
    assert edge.conditions[0].target.agent is None


# ---------------------------------------------------------------------------
# discover_workflows(): loader behaviour
# ---------------------------------------------------------------------------


def test_discover_workflows_missing_dir_returns_empty(tmp_path: Path) -> None:
    assert (
        discover_workflows(
            tmp_path, project_name="proj", known_agents=KNOWN_AGENTS, workflows_dir=tmp_path / "workflows"
        )
        == {}
    )


def test_discover_workflows_dir_one_workflow_per_file(tmp_path: Path) -> None:
    """``workflows/*.yaml`` — one workflow per file, same convention as ``sources/``/``triggers/``."""
    pdir = tmp_path / "workflows"
    pdir.mkdir()
    (pdir / "support.yaml").write_text(
        """
name: support_ticket
description: Triage an inbound ticket
trigger: support_event
steps: [triage]
""",
        encoding="utf-8",
    )
    (pdir / "nightly.yaml").write_text(
        """
name: nightly_digest
trigger: slack_daily_digest
steps: [slack-digest]
""",
        encoding="utf-8",
    )
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents=KNOWN_AGENTS, workflows_dir=pdir)
    assert set(workflows) == {"support_ticket", "nightly_digest"}
    assert workflows["support_ticket"].unique_id == "workflow.proj.support_ticket"
    assert workflows["support_ticket"].source_path == "workflows/support.yaml"


def test_discover_workflows_dir_nested_and_flat_coexist(tmp_path: Path) -> None:
    """Directory depth never affects identity — a nested file and a flat file both resolve."""
    pdir = tmp_path / "workflows"
    (pdir / "deeply" / "nested").mkdir(parents=True)
    (pdir / "deeply" / "nested" / "nightly.yaml").write_text(
        "name: nightly_digest\ntrigger: slack_daily_digest\nsteps: [slack-digest]\n",
        encoding="utf-8",
    )
    (pdir / "support.yaml").write_text(
        "name: support_ticket\ntrigger: support_event\nsteps: [triage]\n",
        encoding="utf-8",
    )
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents=KNOWN_AGENTS, workflows_dir=pdir)
    assert set(workflows) == {"support_ticket", "nightly_digest"}


def test_discover_workflows_dir_duplicate_name_across_files(tmp_path: Path) -> None:
    pdir = tmp_path / "workflows"
    pdir.mkdir()
    (pdir / "a.yaml").write_text(
        "name: nightly_digest\ntrigger: slack_daily_digest\nsteps: [slack-digest]\n",
        encoding="utf-8",
    )
    (pdir / "b.yaml").write_text(
        "name: nightly_digest\ntrigger: slack_daily_digest\nsteps: [slack-digest]\n",
        encoding="utf-8",
    )
    with pytest.raises(ManifestError) as exc_info:
        discover_workflows(tmp_path, project_name="proj", known_agents=KNOWN_AGENTS, workflows_dir=pdir)
    assert exc_info.value.code == "E_WORKFLOW_DUPLICATE_NAME"


def test_discover_workflows_happy_path(tmp_path: Path) -> None:
    pdir = _write(
        tmp_path,
        """
workflows:
  support_ticket:
    description: Triage an inbound ticket, resolve it, close it out
    trigger: support_event
    edges:
      - [START, triage]
      - from: triage
        when: "{{ output.route }}"
        cases: { refund: refund, escalate: escalate }
        default: escalate
      - [refund, close-ticket]
      - [escalate, close-ticket]
      - [close-ticket, END]

  nightly_digest:
    trigger: slack_daily_digest
    steps: [slack-digest]
""",
    )
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents=KNOWN_AGENTS, workflows_dir=pdir)
    assert set(workflows) == {"support_ticket", "nightly_digest"}
    assert workflows["support_ticket"].unique_id == "workflow.proj.support_ticket"
    assert workflows["nightly_digest"].trigger is not None
    assert workflows["nightly_digest"].trigger.ref == "slack_daily_digest"


# ---------------------------------------------------------------------------
# Every E_WORKFLOW_* error.
# ---------------------------------------------------------------------------


def _assert_error(code: str, fn, *args, **kwargs) -> None:
    with pytest.raises(ManifestError) as exc_info:
        fn(*args, **kwargs)
    assert exc_info.value.code == code


def test_e_workflow_unknown_agent() -> None:
    p = _workflow("p", parse_edges([["START", "nope"], ["nope", "END"]], workflow_name="p"))
    _assert_error("E_WORKFLOW_UNKNOWN_AGENT", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_no_entry() -> None:
    p = _workflow("p", parse_edges([["triage", "END"]], workflow_name="p"))
    _assert_error("E_WORKFLOW_NO_ENTRY", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_cycle_no_budget() -> None:
    edges = parse_edges(
        [["START", "triage"], ["triage", "escalate"], ["escalate", "triage"], ["triage", "END"]],
        workflow_name="p",
    )
    p = _workflow("p", edges)
    _assert_error("E_WORKFLOW_CYCLE_NO_BUDGET", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_budget_unused() -> None:
    edges = parse_edges([["START", "triage"], ["triage", "END"]], workflow_name="p")
    p = _workflow("p", edges, max_iterations=3)
    _assert_error("E_WORKFLOW_BUDGET_UNUSED", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_dual_form(tmp_path: Path) -> None:
    pdir = _write(
        tmp_path,
        """
workflows:
  p:
    steps: [triage]
    edges:
      - [START, triage]
      - [triage, END]
""",
    )
    _assert_error(
        "E_WORKFLOW_DUAL_FORM",
        discover_workflows,
        tmp_path,
        project_name="proj",
        known_agents=KNOWN_AGENTS,
        workflows_dir=pdir,
    )


def test_e_workflow_missing_form(tmp_path: Path) -> None:
    """Neither 'steps:' nor 'edges:' declared — distinct from E_WORKFLOW_DUAL_FORM (both)."""
    pdir = _write(tmp_path, "workflows:\n  p:\n    description: no topology at all\n")
    _assert_error(
        "E_WORKFLOW_MISSING_FORM",
        discover_workflows,
        tmp_path,
        project_name="proj",
        known_agents=KNOWN_AGENTS,
        workflows_dir=pdir,
    )


def test_duplicate_key_inside_one_workflow_file_is_last_value_wins(tmp_path: Path) -> None:
    """A duplicate key *inside* one workflow file's own body (e.g. two 'description:'
    entries) is plain YAML last-value-wins, not E_WORKFLOW_DUPLICATE_NAME — that code is
    reserved strictly for two different *files* resolving to the same workflow name.
    """
    pdir = tmp_path / "workflows"
    pdir.mkdir()
    (pdir / "p.yaml").write_text("description: first\ndescription: second\nsteps: [triage]\n", encoding="utf-8")
    workflows = discover_workflows(tmp_path, project_name="proj", known_agents=KNOWN_AGENTS, workflows_dir=pdir)
    assert workflows["p"].description == "second"


def test_e_workflow_reserved_name_workflow(tmp_path: Path) -> None:
    pdir = _write(tmp_path, "workflows:\n  START:\n    steps: [triage]\n")
    _assert_error(
        "E_WORKFLOW_RESERVED_NAME",
        discover_workflows,
        tmp_path,
        project_name="proj",
        known_agents=KNOWN_AGENTS,
        workflows_dir=pdir,
    )


def test_e_workflow_reserved_name_agent(tmp_path: Path) -> None:
    pdir = _write(tmp_path, "workflows:\n  p:\n    steps: [triage]\n")
    _assert_error(
        "E_WORKFLOW_RESERVED_NAME",
        discover_workflows,
        tmp_path,
        project_name="proj",
        known_agents=KNOWN_AGENTS | {"END"},
        workflows_dir=pdir,
    )


def test_e_workflow_unreachable_node() -> None:
    edges = parse_edges(
        [["START", "triage"], ["triage", "END"], ["escalate", "END"]],
        workflow_name="p",
    )
    p = _workflow("p", edges)
    _assert_error("E_WORKFLOW_UNREACHABLE_NODE", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_no_path_to_end() -> None:
    edges = parse_edges(
        [["START", "triage"], ["START", "escalate"], ["escalate", "END"]],
        workflow_name="p",
    )
    p = _workflow("p", edges)
    _assert_error("E_WORKFLOW_NO_PATH_TO_END", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_duplicate_edge() -> None:
    edges = parse_edges(
        [["START", "triage"], ["triage", "END"], ["triage", "END"]],
        workflow_name="p",
    )
    p = _workflow("p", edges)
    _assert_error("E_WORKFLOW_DUPLICATE_EDGE", validate_workflow, p, known_agents=KNOWN_AGENTS)


def test_e_workflow_condition_no_default() -> None:
    with pytest.raises(ManifestError) as exc_info:
        parse_edges(
            [
                ["START", "detect"],
                {
                    "from": "detect",
                    "conditions": [{"field": "severity", "op": "eq", "value": "high", "to": "page-oncall"}],
                },
            ],
            workflow_name="p",
        )
    assert exc_info.value.code == "E_WORKFLOW_CONDITION_NO_DEFAULT"


# ---------------------------------------------------------------------------
# Fan-in worked example (rules 3+4).
# ---------------------------------------------------------------------------


def test_fan_in_under_branch_validates_cleanly() -> None:
    edges = parse_edges(
        [
            ["START", "detect"],
            {
                "from": "detect",
                "conditions": [{"field": "severity", "op": "eq", "value": "high", "to": "page-oncall"}],
                "default": "log-only",
            },
            ["page-oncall", "close-ticket"],
            ["log-only", "close-ticket"],
            ["close-ticket", "END"],
        ],
        workflow_name="p",
    )
    p = _workflow("p", edges)
    validate_workflow(p, known_agents=KNOWN_AGENTS)  # must not raise


def test_workflow_resource_trigger_carries_vars(tmp_path: Path) -> None:
    from abt.workflows import discover_workflows_dir

    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    (workflows_dir / "p.yaml").write_text(
        'trigger:\n  evt:\n    vars:\n      issue_key: "{{ event.issue_key }}"\nsteps: [a, b]\n'
    )
    workflows = discover_workflows_dir(workflows_dir, project_root=tmp_path, project_name="proj")
    assert workflows["p"].trigger is not None
    assert workflows["p"].trigger.ref == "evt"
    assert workflows["p"].trigger.vars == {"issue_key": "{{ event.issue_key }}"}


def test_validate_workflow_accepts_a_source_as_an_edge_endpoint() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [["START", "standup_notes"], ["standup_notes", "slack-digest"], ["slack-digest", "END"]],
    )
    # Must not raise E_WORKFLOW_UNKNOWN_AGENT for 'standup_notes' now that it's a known source.
    validate_workflow(workflow, known_agents={"slack-digest"}, known_sources={"standup_notes"})


def test_validate_workflow_rejects_a_name_in_neither_catalog() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [["START", "mystery"], ["mystery", "slack-digest"], ["slack-digest", "END"]],
    )
    with pytest.raises(ManifestError, match="unknown agent 'mystery'") as exc_info:
        validate_workflow(workflow, known_agents={"slack-digest"}, known_sources={"standup_notes"})
    assert exc_info.value.code == "E_WORKFLOW_UNKNOWN_AGENT"


def test_validate_workflow_rejects_a_name_in_both_catalogs() -> None:
    workflow = _workflow_from_edges("digest", [["START", "dup"], ["dup", "END"]])
    with pytest.raises(ManifestError, match="both an agent and a source") as exc_info:
        validate_workflow(workflow, known_agents={"dup"}, known_sources={"dup"})
    assert exc_info.value.code == "E_WORKFLOW_NODE_NAME_COLLISION"


def test_resolve_workflow_node_kinds_classifies_every_non_sentinel_node() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [["START", "standup_notes"], ["standup_notes", "slack-digest"], ["slack-digest", "END"]],
    )
    kinds = resolve_workflow_node_kinds(workflow, known_agents={"slack-digest"}, known_sources={"standup_notes"})
    assert kinds == {"standup_notes": "source", "slack-digest": "agent"}


def test_validate_workflow_accepts_a_prompt_node() -> None:
    workflow = _workflow_from_edges(
        "digest", [["START", "digest_task"], ["digest_task", "slack-digest"], ["slack-digest", "END"]]
    )
    validate_workflow(workflow, known_agents={"slack-digest"}, known_prompts={"digest_task"})


def test_validate_workflow_rejects_a_name_in_source_and_prompt_catalogs() -> None:
    workflow = _workflow_from_edges("digest", [["START", "dup"], ["dup", "END"]])
    with pytest.raises(ManifestError, match="both a source and a prompt") as exc_info:
        validate_workflow(workflow, known_agents=set(), known_sources={"dup"}, known_prompts={"dup"})
    assert exc_info.value.code == "E_WORKFLOW_NODE_NAME_COLLISION"


def test_resolve_workflow_node_kinds_classifies_a_prompt_node() -> None:
    workflow = _workflow_from_edges(
        "digest", [["START", "digest_task"], ["digest_task", "slack-digest"], ["slack-digest", "END"]]
    )
    kinds = resolve_workflow_node_kinds(workflow, known_agents={"slack-digest"}, known_prompts={"digest_task"})
    assert kinds == {"digest_task": "prompt", "slack-digest": "agent"}


def test_validate_workflow_accepts_an_exposure_node() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [["START", "daily-digest"], ["daily-digest", "slack_digest_exposure"], ["slack_digest_exposure", "END"]],
    )
    validate_workflow(workflow, known_agents={"daily-digest"}, known_exposures={"slack_digest_exposure"})


def test_validate_workflow_accepts_chained_exposure_nodes() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [
            ["START", "daily-digest"],
            ["daily-digest", "slack_digest_exposure"],
            ["slack_digest_exposure", "jira_writeback_exposure"],
            ["jira_writeback_exposure", "END"],
        ],
    )
    validate_workflow(
        workflow,
        known_agents={"daily-digest"},
        known_exposures={"slack_digest_exposure", "jira_writeback_exposure"},
    )


def test_validate_workflow_rejects_an_exposure_routed_back_into_an_agent() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [
            ["START", "daily-digest"],
            ["daily-digest", "slack_digest_exposure"],
            ["slack_digest_exposure", "some-other-agent"],
        ],
    )
    with pytest.raises(ManifestError, match="exposure node") as exc_info:
        validate_workflow(
            workflow,
            known_agents={"daily-digest", "some-other-agent"},
            known_exposures={"slack_digest_exposure"},
        )
    assert exc_info.value.code == "E_WORKFLOW_INVALID_EXPOSURE_EDGE"


def test_validate_workflow_rejects_an_exposure_routed_into_a_literal_respond() -> None:
    """A ``{respond: ...}`` terminal has ``agent=None`` — must not slip past the sink check
    (Copilot finding on PR #303: the old ``agent is not None`` guard let this through)."""
    workflow = _workflow_from_edges(
        "digest",
        [
            ["START", "daily-digest"],
            ["daily-digest", "slack_digest_exposure"],
            {
                "from": "slack_digest_exposure",
                "when": "{{ output.status }}",
                "cases": {"ok": {"respond": "posted"}},
                "default": "END",
            },
        ],
    )
    with pytest.raises(ManifestError, match="exposure node") as exc_info:
        validate_workflow(
            workflow,
            known_agents={"daily-digest"},
            known_exposures={"slack_digest_exposure"},
        )
    assert exc_info.value.code == "E_WORKFLOW_INVALID_EXPOSURE_EDGE"


def test_resolve_workflow_node_kinds_classifies_an_exposure_node() -> None:
    workflow = _workflow_from_edges(
        "digest",
        [["START", "daily-digest"], ["daily-digest", "slack_digest_exposure"], ["slack_digest_exposure", "END"]],
    )
    kinds = resolve_workflow_node_kinds(
        workflow, known_agents={"daily-digest"}, known_exposures={"slack_digest_exposure"}
    )
    assert kinds == {"daily-digest": "agent", "slack_digest_exposure": "exposure"}


def test_unknown_workflow_key_names_the_file_and_suggests_the_closest_key(tmp_path: Path) -> None:
    from abt.exceptions import ManifestError
    from abt.workflows import discover_workflows

    (tmp_path / "workflows").mkdir()
    (tmp_path / "workflows" / "w.yaml").write_text("stepz:\n  - a\n", encoding="utf-8")
    with pytest.raises(ManifestError) as exc_info:
        discover_workflows(
            tmp_path,
            project_name="p",
            known_agents={"a"},
            known_sources=set(),
            known_prompts=set(),
            known_exposures=set(),
            workflows_dir=tmp_path / "workflows",
        )
    message = str(exc_info.value)
    assert "workflows/w.yaml" in message
    assert "stepz: unknown key. Did you mean 'steps'?" in message
    assert "errors.pydantic.dev" not in message
