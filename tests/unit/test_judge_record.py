"""Tests for manifest/docs serialisation of test checks."""

from __future__ import annotations

from abt.evaluation.models import Checks
from abt.project import ProjectConfig
from abt.testing.judge_record import check_records_for_docs


def test_check_records_resolve_the_judge_for_says_only() -> None:
    cfg = ProjectConfig(judge_model_id="cfg-judge", judge_temperature=0.25)
    recs = check_records_for_docs(Checks(says=["is polite"], called=["lookup"]), cfg=cfg, default_model="fallback")
    assert [(r.type, r.criteria, r.value, r.model_id, r.temperature) for r in recs] == [
        ("says", "is polite", "", "cfg-judge", 0.25),
        ("called", "", "lookup", "", None),
    ]


def test_check_records_fall_back_to_default_model() -> None:
    [rec] = check_records_for_docs(Checks(says=["c"]), cfg=ProjectConfig(), default_model="bedrock-model")
    assert rec.model_id == "bedrock-model"


def test_check_records_cover_every_check_and_judge_golden() -> None:
    checks = Checks(json_schema={"type": "object"}, golden={"file": "baselines/a.md"}, max_seconds=30)
    recs = check_records_for_docs(checks, cfg=ProjectConfig(judge_model_id="j"), default_model="m")
    assert [(r.type, r.criteria, r.value, r.model_id) for r in recs] == [
        ("json_schema", "", '{"type":"object"}', ""),
        ("golden", "is at least as accurate, complete and clear as the baseline answer (baselines/a.md)", "", "j"),
        ("max_seconds", "", "30", ""),
    ]
