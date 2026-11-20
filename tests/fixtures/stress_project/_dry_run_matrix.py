"""Shared ``abt … --dry-run`` cases for ``dry_run_smoke.py`` and integration tests.

Each argv list uses the placeholder ``"{root}"`` for ``--project-root`` / ``--profiles-dir``;
callers substitute the real project path.
"""

from __future__ import annotations

# (argv template with "{root}", expected substrings in CLI output)
DRY_RUN_CASES: list[tuple[list[str], tuple[str, ...]]] = [
    (
        # e2e-slack-investigator's own `prompts:` (e2e_slack_roundtrip) contains a
        # {{ source('slack_thread') }} ref that only resolves through its workflow
        # (workflows/e2e_slack_investigator.yaml) — a bare dry-run needs an explicit
        # literal -p to avoid that own-turn fallback.
        [
            "run",
            "-s",
            "e2e-slack-investigator",
            "-p",
            "Summarize this thread.",
            "--project-root",
            "{root}",
            "--profiles-dir",
            "{root}",
            "--dry-run",
        ],
        ("Run target", "e2e-slack-investigator"),
    ),
    (
        #: a bare name always dry-runs the agent's full
        # upstream closure. ``abt run`` has no isolation mode.
        [
            "run",
            "-s",
            "stg-mixed",
            "-p",
            "ping",
            "--project-root",
            "{root}",
            "--profiles-dir",
            "{root}",
            "--dry-run",
        ],
        ("stg-mixed",),
    ),
    (
        [
            "run",
            "-s",
            "contract-seq-head",
            "-p",
            "ping",
            "--project-root",
            "{root}",
            "--profiles-dir",
            "{root}",
            "--dry-run",
        ],
        ("contract-seq-leaf", "contract-seq-head", "→"),
    ),
    (
        [
            "run",
            "-s",
            "model-leaf",
            "-p",
            "smoke-seq",
            "--project-root",
            "{root}",
            "--profiles-dir",
            "{root}",
            "--dry-run",
        ],
        ("model-leaf", "smoke-seq", "Prompt stem/raw="),
    ),
    (
        [
            "test",
            "--project-root",
            "{root}",
            "--profiles-dir",
            "{root}",
            "--dry-run",
        ],
        ("Test suites", "model-leaf", "all_assertion_types"),
    ),
    (
        [
            "run",
            "-s",
            "par-smoke-head-acc",
            "-p",
            "ping",
            "--project-root",
            "{root}",
            "--profiles-dir",
            "{root}",
            "--dry-run",
        ],
        ("par-smoke-leaf-a", "par-smoke-leaf-b", "par-smoke-head-acc"),
    ),
]


def resolve_argv(argv_template: list[str], root: str) -> list[str]:
    return [root if x == "{root}" else x for x in argv_template]
