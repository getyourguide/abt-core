"""Unit tests for ``abt graph`` — the read-only ``workflows/*.yaml`` topology renderer.

Covers the loader (schema validation, steps: desugaring), the analysis (entry,
cycles), and — the primary acceptance requirement — that a ``steps:`` sugar
workflow and its hand-written ``edges:`` twin render byte-identically in both
``text`` and ``mermaid`` formats. A separate CLI-level test proves the real
``abt graph`` command end to end via ``click.testing.CliRunner``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from abt.cli import _cli
from abt.commands.graph_render import (
    GraphRenderError,
    find_cycle_edges,
    load_workflow,
    render_workflow,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_workflows_yaml(root: Path, text: str) -> None:
    """Parse a ``workflows:\\n  <name>:\\n    ...`` mapping and write
    one file per workflow under ``root/workflows/<name>.yaml``.
    """
    data = yaml.safe_load(text) or {}
    raw = data.get("workflows", {})
    pdir = root / "workflows"
    pdir.mkdir(parents=True, exist_ok=True)
    for name, body in raw.items():
        (pdir / f"{name}.yaml").write_text(yaml.safe_dump(body or {}, sort_keys=False), encoding="utf-8")


def test_sugar_and_explicit_edges_render_byte_identical_text(tmp_path: Path) -> None:
    sugar = tmp_path / "sugar"
    explicit = tmp_path / "explicit"
    _write_workflows_yaml(
        sugar,
        """
        workflows:
          nightly_digest:
            description: Nightly digest
            trigger: slack_daily_digest
            steps: [fetch, summarize, publish]
        """,
    )
    _write_workflows_yaml(
        explicit,
        """
        workflows:
          nightly_digest:
            description: Nightly digest
            trigger: slack_daily_digest
            edges:
              - [START, fetch]
              - [fetch, summarize]
              - [summarize, publish]
              - [publish, END]
        """,
    )
    p1 = load_workflow(sugar, "nightly_digest")
    p2 = load_workflow(explicit, "nightly_digest")
    assert render_workflow(p1, fmt="text") == render_workflow(p2, fmt="text")
    assert render_workflow(p1, fmt="mermaid") == render_workflow(p2, fmt="mermaid")


def test_desugar_steps_produces_start_to_end_chain(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          p:
            steps: [a, b, c]
        """,
    )
    workflow = load_workflow(tmp_path, "p")
    rendered = render_workflow(workflow, fmt="text")
    assert "a → b → c → END" in rendered
    assert "START" not in rendered


def test_conditional_cases_with_response_terminal(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          triage:
            trigger: support_event
            edges:
              - [START, classify]
              - from: classify
                when: "{{ output.route }}"
                cases:
                  refund: refund
                  spam: { respond: "ignored" }
                default: refund
              - [refund, END]
        """,
    )
    workflow = load_workflow(tmp_path, "triage")
    rendered = render_workflow(workflow, fmt="text")
    assert '[case spam] respond "ignored"' in rendered
    assert "classify  [switch {{ output.route }}]" in rendered
    assert "[case spam] respond" in rendered


def test_workflow_with_token_budget_scope_still_renders(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          p:
            token_budget_scope: thread
            steps: [a, b]
        """,
    )
    assert render_workflow(load_workflow(tmp_path, "p"), fmt="text").endswith("a → b → END\n")


def test_workflow_with_tags_still_renders(tmp_path: Path) -> None:
    """``tags:`` is a legal workflow key at compile time, so ``abt graph`` must accept it too."""
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          p:
            tags: [team:infra]
            steps: [a, b]
        """,
    )
    assert render_workflow(load_workflow(tmp_path, "p"), fmt="text").endswith("a → b → END\n")


def test_cycle_is_detected_and_marked(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          retry:
            trigger: every_morning
            max_iterations: 3
            edges:
              - [START, detect]
              - from: detect
                conditions:
                  - { field: severity, op: eq, value: high, to: page-oncall }
                default: log-only
              - [page-oncall, retry-check]
              - from: retry-check
                conditions:
                  - { field: needs_retry, op: eq, value: true, to: detect }
                default: END
              - [log-only, END]
        """,
    )
    workflow = load_workflow(tmp_path, "retry")
    assert ("retry-check", "detect") in find_cycle_edges(workflow)
    rendered = render_workflow(workflow, fmt="text")
    assert "[if needs_retry eq True] ↺ detect" in rendered
    assert "Cycles" not in rendered


def test_cycle_and_conditions_branch_render_correctly_in_mermaid(tmp_path: Path) -> None:
    """Regression coverage for render_mermaid's cycle-marker and conditions:-branch paths.

    render_text has direct coverage of these via test_cycle_is_detected_and_marked, but
    render_mermaid has its own separate code path (dashed `-.->` cycle arrow + `[cycle]`
    label suffix, and its own conditions: label rendering) that had zero test coverage.
    """
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          retry:
            trigger: every_morning
            max_iterations: 3
            edges:
              - [START, detect]
              - from: detect
                conditions:
                  - { field: severity, op: eq, value: high, to: page-oncall }
                default: log-only
              - [page-oncall, retry-check]
              - from: retry-check
                conditions:
                  - { field: needs_retry, op: eq, value: true, to: detect }
                default: END
              - [log-only, END]
        """,
    )
    workflow = load_workflow(tmp_path, "retry")
    rendered = render_workflow(workflow, fmt="mermaid")

    # conditions:-branch labels (both the non-cycle one on detect, and the one on
    # retry-check that also happens to be the cycle edge) must appear with field/op/value.
    assert "severity eq 'high'" in rendered
    assert "needs_retry eq True" in rendered

    # The retry-check -> detect edge closes a cycle: dashed arrow, distinct from the
    # plain "-->" edges, with a "[cycle]" suffix on its label.
    assert "retry_check -.->|needs_retry eq True [cycle]| detect" in rendered
    # Non-cycle conditions edge stays a plain solid arrow with no [cycle] marker.
    assert "detect -->|severity eq 'high'| page_oncall" in rendered
    assert "detect -.->" not in rendered
    # default edges on the cyclic node's own conditional group are unaffected.
    assert "retry_check -->|default| END" in rendered


def test_fan_in_under_branch_worked_example_from_design_doc(tmp_path: Path) -> None:
    """Design doc rule 3+4 worked check: dead branch must not block the join."""
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          fanin:
            edges:
              - [START, classify]
              - from: classify
                cases: { x: a, y: b }
                default: b
              - [a, join]
              - [b, join]
              - [join, END]
        """,
    )
    workflow = load_workflow(tmp_path, "fanin")
    rendered = render_workflow(workflow, fmt="text")
    # This renderer only draws the static graph (it does not simulate dead-edge
    # propagation at runtime) — both a and b show as feeding join, which is drawn once.
    assert "[case x] a → ↓ join" in rendered
    assert "[case y, default] b → ↓ join" in rendered
    assert rendered.count("join → END") == 1


@pytest.mark.parametrize(
    "yaml_body,expected_msg",
    [
        (
            "workflows:\n  p:\n    steps: [a]\n    edges:\n      - [START, a]\n",
            "exactly one of",
        ),
        (
            "workflows:\n  p:\n    unknown_key: 1\n    steps: [a]\n",
            "unknown key",
        ),
        (
            "workflows:\n  p:\n    edges:\n      - from: a\n        cases: {x: b}\n",
            "missing required 'default'",
        ),
        (
            "workflows:\n  p:\n    edges:\n      - from: a\n        cases: {x: b}\n        conditions: []\n        default: c\n",
            "exactly one of 'cases'/'conditions'",
        ),
    ],
)
def test_schema_violations_raise_graph_render_error(tmp_path: Path, yaml_body: str, expected_msg: str) -> None:
    _write_workflows_yaml(tmp_path, yaml_body)
    with pytest.raises(GraphRenderError, match=expected_msg):
        load_workflow(tmp_path, "p")


def test_unknown_workflow_name_lists_available(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        "workflows:\n  known:\n    steps: [a]\n",
    )
    with pytest.raises(GraphRenderError, match="known"):
        load_workflow(tmp_path, "missing")


def test_missing_workflows_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(GraphRenderError, match="No workflows found"):
        load_workflow(tmp_path, "anything")


def test_trigger_vars_are_listed_with_their_binding(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          support_ticket:
            trigger:
              support_event:
                vars:
                  ticket_id: "{{ event.raw.id }}"
            edges:
              - [START, triage]
              - [triage, close-ticket]
              - [close-ticket, END]
        """,
    )
    workflow = load_workflow(tmp_path, "support_ticket")
    rendered = render_workflow(workflow, fmt="text")
    assert "Trigger vars\n  ticket_id  {{ event.raw.id }}\n" in rendered


def test_trigger_vars_section_omitted_when_workflow_binds_none(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        "workflows:\n  p:\n    trigger: some_trigger\n    steps: [a]\n",
    )
    workflow = load_workflow(tmp_path, "p")
    rendered = render_workflow(workflow, fmt="text")
    assert "Trigger vars" not in rendered


def test_workflow_trigger_bound_mapping_shape_parses_to_ref_name(tmp_path: Path) -> None:
    """A workflow's own ``trigger:`` may now be a single-key mapping (bound vars), the same
    shape ``sources:``/``exposures:``/an agent's own ``trigger:`` already accept — this must
    not raise ``E_GRAPH_SCHEMA``, and ``Workflow.trigger`` still comes out as the plain ref
    name for this module's name-based lookups/display."""
    _write_workflows_yaml(
        tmp_path,
        (
            "workflows:\n"
            "  support_ticket:\n"
            "    trigger:\n"
            "      support_event:\n"
            "        vars:\n"
            '          issue_key: "{{ event.raw.key }}"\n'
            "    steps: [triage]\n"
        ),
    )
    workflow = load_workflow(tmp_path, "support_ticket")
    assert workflow.trigger == "support_event"


def test_workflow_trigger_invalid_shape_raises_schema_error(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        "workflows:\n  p:\n    trigger: {a: {}, b: {}}\n    steps: [x]\n",
    )
    with pytest.raises(GraphRenderError, match="trigger must be a string or a single-key mapping"):
        load_workflow(tmp_path, "p")


def test_workflow_trigger_non_string_key_raises_schema_error(tmp_path: Path) -> None:
    """A single-key mapping whose key isn't a (non-empty) string — e.g. YAML's ``1: {}`` —
    must raise the same schema error as any other invalid shape, not silently return a
    non-string ``Workflow.trigger``."""
    _write_workflows_yaml(
        tmp_path,
        "workflows:\n  p:\n    trigger: {1: {}}\n    steps: [x]\n",
    )
    with pytest.raises(GraphRenderError, match="trigger must be a string or a single-key mapping"):
        load_workflow(tmp_path, "p")


def test_cli_graph_command_real_invocation_linear_and_conditional(tmp_path: Path) -> None:
    """Exercises `abt graph <name> --project-root <dir>` through the real CLI group."""
    root = tmp_path / "project"
    _write(root / "abt.yaml", "profile: example\npaths:\n  agents: agents\n")
    _write_workflows_yaml(
        root,
        """
        workflows:
          nightly_digest:
            description: Nightly digest
            trigger: slack_daily_digest
            steps: [fetch, summarize, publish]
          support_ticket:
            trigger: support_event
            edges:
              - [START, triage]
              - from: triage
                cases: { refund: refund, spam: { respond: "ignored" } }
                default: refund
              - [refund, END]
        """,
    )
    for name in ("fetch", "summarize", "publish", "triage", "refund"):
        _write(root / "agents" / f"{name}.md", f"---\nname: {name}\ndescription: {name}\n---\nbody\n")

    runner = CliRunner()
    result = runner.invoke(_cli, ["graph", "nightly_digest", "--project-root", str(root)])
    assert result.exit_code == 0, result.output
    assert "fetch → summarize → publish → END" in result.output

    result2 = runner.invoke(_cli, ["graph", "support_ticket", "--project-root", str(root), "--format", "mermaid"])
    assert result2.exit_code == 0, result2.output
    assert "flowchart TD" in result2.output
    assert "respond: ignored" in result2.output

    result3 = runner.invoke(_cli, ["graph", "does-not-exist", "--project-root", str(root)])
    assert result3.exit_code != 0
    assert result3.exception is not None
    assert "No workflow named" in str(result3.exception)


def test_text_render_is_a_tree_with_one_block_per_fan_in_node(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        """
        workflows:
          shape:
            description: Triage then close
            trigger: support_event
            edges:
              - [START, ticket]
              - [ticket, triage]
              - from: triage
                conditions:
                  - { field: severity, op: eq, value: high, to: page }
                default: close
              - [page, close]
              - [close, END]
        """,
    )
    rendered = render_workflow(load_workflow(tmp_path, "shape"), fmt="text")
    assert rendered == (
        "shape\n"
        "Triage then close\n"
        "trigger: support_event\n"
        "\n"
        "ticket → triage\n"
        "├─ [if severity eq 'high'] page → ↓ close\n"
        "└─ [default] ↓ close\n"
        "\n"
        "close → END\n"
    )


def _render_edges(tmp_path: Path, edges_yaml: str, *, extra: str = "") -> str:
    _write_workflows_yaml(tmp_path, f"workflows:\n  w:\n{extra}    edges:\n{edges_yaml}")
    return render_workflow(load_workflow(tmp_path, "w"), fmt="text")


@pytest.mark.parametrize(
    ("edges", "extra", "expected_body"),
    [
        pytest.param(
            "      - [START, a]\n      - [START, b]\n      - [a, b]\n      - [b, END]\n",
            "",
            "\na → ↓ b\n\nb → END\n",
            id="root-is-also-a-join",
        ),
        pytest.param(
            "      - [START, a]\n      - [a, END]\n      - [x, y]\n      - [y, END]\n",
            "",
            "\na → END\n\nNot reachable from START\nx → y → END\n",
            id="edges-unreachable-from-start-stay-visible",
        ),
        pytest.param(
            "      - [x, END]\n",
            "",
            "\n(START has no outbound edge)\n\nNot reachable from START\nx → END\n",
            id="no-start-edge",
        ),
        pytest.param("      - [START, END]\n", "", "\nEND\n", id="start-straight-to-end"),
        pytest.param(
            "      - [START, a]\n"
            "      - from: a\n"
            "        conditions: [{ field: ok, op: eq, value: false, to: a }]\n"
            "        default: END\n",
            "    max_iterations: 2\n",
            "max iterations per node: 2\n\na\n├─ [if ok eq False] ↺ a\n└─ [default] END\n",
            id="self-loop",
        ),
        pytest.param(
            "      - [START, a]\n      - [a, b]\n      - [a, c]\n      - [b, d]\n      - [c, d]\n"
            "      - [a, e]\n      - [d, e]\n      - [e, END]\n",
            "",
            "\na\n├─ b → ↓ d\n├─ c → ↓ d\n└─ ↓ e\n\nd → ↓ e\n\ne → END\n",
            id="join-feeding-a-join",
        ),
    ],
)
def test_text_render_edge_shapes(tmp_path: Path, edges: str, extra: str, expected_body: str) -> None:
    rendered = _render_edges(tmp_path, edges, extra=extra)
    assert rendered == f"w\n{expected_body}"
    assert "↑" not in rendered


def test_text_render_draws_every_declared_edge_target(tmp_path: Path) -> None:
    rendered = _render_edges(
        tmp_path,
        "      - [START, a]\n      - [a, b]\n      - [a, c]\n      - [b, d]\n      - [c, d]\n      - [d, END]\n"
        "      - [orphan, d]\n",
    )
    for node in ("a", "b", "c", "d", "orphan"):
        assert node in rendered


def test_text_render_trigger_var_with_empty_binding_has_no_gap(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        "workflows:\n  t:\n    trigger:\n      ev:\n        vars:\n          k: ''\n    steps: [a]\n",
    )
    rendered = render_workflow(load_workflow(tmp_path, "t"), fmt="text")
    assert rendered.endswith("Trigger vars\n  k\n")


def test_text_render_long_description_wraps(tmp_path: Path) -> None:
    _write_workflows_yaml(tmp_path, "workflows:\n  d:\n    description: " + "word " * 60 + "\n    steps: [a]\n")
    header = render_workflow(load_workflow(tmp_path, "d"), fmt="text").split("\n\n")[0]
    assert all(len(line) <= 88 for line in header.splitlines())
    assert len(header.splitlines()) > 2


def test_branches_sharing_a_target_collapse_into_one_line(tmp_path: Path) -> None:
    rendered = _render_edges(
        tmp_path,
        "      - [START, a]\n"
        "      - from: a\n"
        "        cases: { x: b, y: c }\n"
        "        default: b\n"
        "      - [b, END]\n"
        "      - [c, END]\n",
    )
    assert rendered == "w\n\na\n├─ [case x, default] b → END\n└─ [case y] c → END\n"


def test_description_is_cut_to_its_first_sentence(tmp_path: Path) -> None:
    _write_workflows_yaml(
        tmp_path,
        "workflows:\n  d:\n    description: Triage then close. Long fixture backstory follows.\n    steps: [a]\n",
    )
    rendered = render_workflow(load_workflow(tmp_path, "d"), fmt="text")
    assert rendered.startswith("d\nTriage then close.\n\n")
    assert "backstory" not in rendered
