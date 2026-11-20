"""Map test checks to :class:`JudgeAssertionRecord` for manifest / docs."""

from __future__ import annotations

from abt.artifacts.models import JudgeAssertionRecord
from abt.evaluation.models import Checks
from abt.project import ProjectConfig

#: Checks the judge answers; their record carries the judge model they resolve to.
JUDGED_CHECKS = frozenset({"says", "golden"})


def check_records_for_docs(checks: Checks, *, cfg: ProjectConfig, default_model: str) -> list[JudgeAssertionRecord]:
    """One record per check (``says``, ``called``, …); judged ones carry the judge model."""
    judge = (cfg.judge_model_id or default_model or "(default)").strip() or "(default)"
    return [
        JudgeAssertionRecord(type=kind, criteria=what, model_id=judge, temperature=cfg.judge_temperature)
        if kind in JUDGED_CHECKS
        else JudgeAssertionRecord(type=kind, value=what)
        for kind, what in checks.items()
    ]
