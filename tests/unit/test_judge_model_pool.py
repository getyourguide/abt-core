"""The judge model pool must not hand one profile's model to another profile."""

from __future__ import annotations

from unittest.mock import patch

from abt.evaluation import judge_model_pool
from abt.profiles.models import ProfileTarget


def _profile(api_key: str) -> ProfileTarget:
    return ProfileTarget(
        model_id="anthropic:claude-haiku-5-5",
        credentials={"anthropic": {"api_key": api_key}},
    )


def test_pool_builds_one_model_per_profile_configuration() -> None:
    judge_model_pool._pool.clear()

    with patch.object(judge_model_pool, "create_model", side_effect=lambda *a, **k: object()) as create:
        a1 = judge_model_pool.get_judge_model(_profile("key-a"), model_id=None, temperature=None)
        b = judge_model_pool.get_judge_model(_profile("key-b"), model_id=None, temperature=None)
        a2 = judge_model_pool.get_judge_model(_profile("key-a"), model_id=None, temperature=None)

    assert a1 is not b
    assert a1 is a2
    assert create.call_count == 2
