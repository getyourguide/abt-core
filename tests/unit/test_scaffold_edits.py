"""Exact-match edits: the rules that keep ``abt modify`` from changing text the model didn't see."""

import pytest

from abt.commands.scaffold.edits import EditError, FileEdit, apply_edits


def test_replaces_the_single_occurrence() -> None:
    edits = [FileEdit(path="a.md", old="Say hello.", new="Say hi.")]

    assert apply_edits("Intro.\nSay hello.\n", edits, path="a.md") == "Intro.\nSay hi.\n"


def test_later_edits_see_the_result_of_earlier_ones() -> None:
    edits = [
        FileEdit(path="a.md", old="alpha", new="beta"),
        FileEdit(path="a.md", old="beta", new="gamma"),
    ]

    assert apply_edits("alpha\n", edits, path="a.md") == "gamma\n"


def test_an_empty_new_text_deletes_the_match() -> None:
    assert apply_edits("keep\ndrop\n", [FileEdit(path="a.md", old="drop\n", new="")], path="a.md") == "keep\n"


def test_refuses_text_that_is_not_in_the_file() -> None:
    with pytest.raises(EditError, match="was not found"):
        apply_edits("Say hello.\n", [FileEdit(path="a.md", old="Say bye.", new="x")], path="a.md")


def test_refuses_text_that_occurs_more_than_once() -> None:
    with pytest.raises(EditError, match="occurs 2 times"):
        apply_edits("same\nsame\n", [FileEdit(path="a.md", old="same", new="other")], path="a.md")


def test_refuses_an_empty_old_text() -> None:
    with pytest.raises(EditError, match="is empty"):
        apply_edits("text\n", [FileEdit(path="a.md", old="", new="x")], path="a.md")
