"""Branch coverage for :func:`~abt.runner.cli_args.parse_runner_cli_args` validation helpers."""

from __future__ import annotations

import pytest

from abt.profiles import ProfileTarget
from abt.runner.cli_args import parse_runner_cli_args

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def test_parse_lazy_mutually_exclusive_raises() -> None:
    with pytest.raises(ValueError, match="--lazy and --no-lazy"):
        parse_runner_cli_args(["compile", "--lazy", "--no-lazy"], {})


def test_parse_fr_alias_normalized() -> None:
    o = parse_runner_cli_args(["compile", "-fr"], {})
    assert o.final_response is True


@pytest.mark.parametrize(("flag", "expected"), [("--live", True), ("--no-live", False)])
def test_parse_live_pair_sets_live_compile(flag: str, expected: bool) -> None:
    assert parse_runner_cli_args(["compile", flag], {}).live_compile is expected


def test_parse_live_compile_unset_defers_to_project_default() -> None:
    assert parse_runner_cli_args(["compile"], {}).live_compile is None


def test_rejects_tags_on_compile() -> None:
    with pytest.raises(ValueError, match="--tags"):
        parse_runner_cli_args(["compile", "--tags"], {})


def test_rejects_prompt_on_compile() -> None:
    with pytest.raises(ValueError, match="-p/--prompt"):
        parse_runner_cli_args(["compile", "-p", "nope"], {})


def test_rejects_context_on_list() -> None:
    with pytest.raises(ValueError, match="--context"):
        parse_runner_cli_args(["list", "--context", "/tmp/c.txt"], {})


def test_rejects_no_show_llm_on_compile() -> None:
    with pytest.raises(ValueError, match="show-llm-output"):
        parse_runner_cli_args(["compile", "--no-show-llm-output"], {})


def test_rejects_filter_agent_on_run() -> None:
    with pytest.raises(ValueError, match="--agent"):
        parse_runner_cli_args(
            ["run", "-s", "a", "-p", "x", "--agent", "other"],
            {},
        )


def test_kwargs_profiles_dir_none_clears() -> None:
    o = parse_runner_cli_args(
        ["compile", "--profiles-dir", "/tmp/p"],
        {"profiles_dir": None},
    )
    assert o.profiles_dir is None


def test_kwargs_workspace_none() -> None:
    o = parse_runner_cli_args(["run", "-s", "a", "-p", "x", "--workspace", "/w"], {"workspace": None})
    assert o.workspace is None


def test_kwargs_target_none() -> None:
    o = parse_runner_cli_args(["compile", "--target", "dev"], {"target": None})
    assert o.target is None


def test_kwargs_vars_type_error() -> None:
    with pytest.raises(TypeError, match="vars"):
        parse_runner_cli_args(["compile"], {"vars": "not-a-dict"})


def test_kwargs_lazy_none() -> None:
    o = parse_runner_cli_args(["compile", "--lazy"], {"lazy": None})
    assert o.lazy is None


def test_kwargs_test_name_strips_empty() -> None:
    o = parse_runner_cli_args(["test"], {"test_name": "   "})
    assert o.test_name is None


def test_kwargs_profile_target_accepted() -> None:
    pt = ProfileTarget(type="openai", model_id="m", region="", temperature=0.0, max_tokens=1)
    o = parse_runner_cli_args(["compile"], {"profile": pt})
    assert o.profile is pt
