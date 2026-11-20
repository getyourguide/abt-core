"""The review prompt shown before ``abt create`` / ``abt modify`` writes anything."""

import click
from click.testing import CliRunner

from abt.cli._scaffold_prompts import confirm_prompt


def _confirm_in_a_command(summary: str, typed: str) -> tuple[int, str]:
    @click.command()
    def _cmd() -> None:
        click.echo(f"ANSWER={confirm_prompt('Apply these changes')(summary)}")

    result = CliRunner().invoke(_cmd, input=typed)
    return result.exit_code, result.output


def test_confirm_prompt_returns_the_answer_for_a_short_summary() -> None:
    exit_code, output = _confirm_in_a_command("1 file(s) will change: 0 new, 1 edited (+1 -1 lines)", "y\n")

    assert exit_code == 0
    assert "1 file(s) will change" in output
    assert "ANSWER=True" in output


def _result(**usage):
    from abt.commands.scaffold.engine import ScaffoldResult
    from abt.commands.scaffold.model import ModelUsage

    model_usage = ModelUsage()
    for name, value in usage.items():
        setattr(model_usage, name, value)
    return ScaffoldResult(applied=True, summary="", manifest=None, attempts=2, usage=model_usage)


def test_report_usage_omits_tokens_a_provider_did_not_report(monkeypatch) -> None:
    from abt.cli._scaffold_prompts import report_usage

    said: list[str] = []
    monkeypatch.setattr("abt.cli._scaffold_prompts.info", said.append)

    report_usage(_result(calls=3), max_attempts=3)
    report_usage(_result(calls=3, input_tokens=100, output_tokens=7), max_attempts=3)

    assert said[0] == "Model usage: 3 calls; attempt 2 of 3."
    assert said[1] == "Model usage: 3 calls, 100 input / 7 output tokens; attempt 2 of 3."


def test_question_callback_is_off_without_a_terminal_or_with_no_questions(monkeypatch) -> None:
    import sys

    from abt.cli._scaffold_prompts import ask_prompt, question_callback

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    assert question_callback(no_questions=False) is ask_prompt
    assert question_callback(no_questions=True) is None
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert question_callback(no_questions=False) is None


def test_confirm_prompt_prints_a_long_change_in_full_without_a_pager_and_repeats_the_count(monkeypatch) -> None:
    """A pager clears the diff when it closes, leaving the question with nothing to decide on."""

    def no_pager(_text):
        raise AssertionError("the review must not open a pager")

    monkeypatch.setenv("LINES", "24")
    monkeypatch.setattr("abt.cli._scaffold_prompts.click.echo_via_pager", no_pager)
    long_summary = "COUNT LINE\n\n" + "\n".join(f"line {i}" for i in range(500))

    exit_code, output = _confirm_in_a_command(long_summary, "n\n")

    assert exit_code == 0
    assert "line 0" in output and "line 499" in output
    assert output.count("COUNT LINE") == 2  # once at the top, once again right above the question
    assert "ANSWER=False" in output


_SAMPLE_REVIEW = """\
1 file will change (0 new, 1 edited, +2 -1 lines)

~ agents/a.md
--- a/agents/a.md
+++ b/agents/a.md
@@ -1,2 +1,3 @@
 keep
-old line
+ new indented
+new line

+ prompts/p.md (new)
    first line
"""


def test_color_summary_marks_additions_removals_and_headers(monkeypatch) -> None:
    from abt.cli._scaffold_prompts import _color_summary

    monkeypatch.setattr("abt.cli._scaffold_prompts.use_color", lambda: True)

    colored = _color_summary(_SAMPLE_REVIEW)

    assert "\x1b[1m~ agents/a.md" in colored  # file header: bold
    assert "\x1b[32m+new line" in colored  # added line: green
    assert "\x1b[32m+ new indented" in colored  # an added line that starts with a space is not a file header
    assert "\x1b[31m-old line" in colored  # removed line: red
    assert "\x1b[32m    first line" in colored  # content of a new file: green
    assert " keep" in colored.splitlines()  # context line untouched


def test_color_summary_is_unchanged_when_color_is_off(monkeypatch) -> None:
    from abt.cli._scaffold_prompts import _color_summary

    monkeypatch.setattr("abt.cli._scaffold_prompts.use_color", lambda: False)

    assert _color_summary(_SAMPLE_REVIEW) == _SAMPLE_REVIEW


def test_short_summary_keeps_the_first_paragraph_on_one_line_without_markdown() -> None:
    from abt.cli._scaffold_prompts import short_summary

    text = "Created a **support router** workflow\nthat classifies messages.\n\nThe workflow includes:\n- one\n- two"

    assert short_summary(text) == "Created a support router workflow that classifies messages."
    assert short_summary("") == ""


def test_short_summary_cuts_a_long_paragraph_at_a_word_boundary() -> None:
    from abt.cli._scaffold_prompts import short_summary

    cut = short_summary("word " * 200, limit=50)

    assert cut.endswith("…") and len(cut) <= 51 and "wor…" not in cut


def test_plural() -> None:
    from abt.cli._scaffold_prompts import plural

    assert (plural(1, "file"), plural(2, "file"), plural(0, "file")) == ("1 file", "2 files", "0 files")


def _router_project(tmp_path):
    root = tmp_path.resolve()
    (root / "prompts").mkdir()
    (root / "workflows").mkdir()
    (root / "prompts" / "intake.md").write_text("Classify: {{ var('support_message', 'No message provided') }}\n")
    (root / "workflows" / "router.yaml").write_text(
        "edges:\n  - [START, intake]\n  - [intake, classifier]\n  - [classifier, END]\n"
    )
    return root


def test_next_step_for_a_workflow_names_the_variables_its_prompt_nodes_read(monkeypatch, tmp_path) -> None:
    """A workflow that starts with a prompt node reads its input from variables. Without them the first run
    silently uses the defaults, so the suggested command has to name them."""
    from abt.cli._scaffold_prompts import next_step

    said: list[str] = []
    monkeypatch.setattr("abt.cli._scaffold_prompts.step", said.append)
    root = _router_project(tmp_path)

    next_step([root / "workflows" / "router.yaml"], root)  # the prompt file itself was not part of this change

    assert said == ["Try it: abt dispatch -s router --vars '{support_message: \"<support_message>\"}'"]


def test_next_step_for_a_workflow_without_variables_is_the_plain_command(monkeypatch, tmp_path) -> None:
    from abt.cli._scaffold_prompts import next_step

    said: list[str] = []
    monkeypatch.setattr("abt.cli._scaffold_prompts.step", said.append)
    root = tmp_path.resolve()
    (root / "workflows").mkdir()
    (root / "workflows" / "daily.yaml").write_text("steps: [a, b]\n")

    next_step([root / "workflows" / "daily.yaml", root / "agents" / "a.md"], root)

    assert said == ["Try it: abt dispatch -s daily"]  # the workflow wins over its agents


def test_next_step_for_an_agent_asks_for_a_message_because_abt_run_requires_one(monkeypatch, tmp_path) -> None:
    from abt.cli._scaffold_prompts import next_step

    said: list[str] = []
    monkeypatch.setattr("abt.cli._scaffold_prompts.step", said.append)
    root = tmp_path.resolve()

    next_step([root / "agents" / "greeter.md"], root)

    assert said == ['Try it: abt run -s greeter -p "<your message>"']


def test_next_step_falls_back_to_a_generic_hint_when_nothing_runnable_was_written(monkeypatch, tmp_path) -> None:
    from abt.cli._scaffold_prompts import next_step

    said: list[str] = []
    monkeypatch.setattr("abt.cli._scaffold_prompts.step", said.append)
    root = tmp_path.resolve()

    next_step([root / "prompts" / "p.md"], root)

    assert "abt run -s <agent> -p" in said[0] and "abt dispatch -s <workflow>" in said[0]
