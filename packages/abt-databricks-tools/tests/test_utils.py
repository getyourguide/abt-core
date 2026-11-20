"""Tests for utils used by databricks tools."""

from __future__ import annotations

import pytest
from abt.integrations.databricks.utils import extract_job_id, extract_run_id


def test_extract_job_and_run_ids() -> None:
    assert extract_job_id("https://dbc.example.com/#job/42") == "42"
    assert extract_run_id("https://dbc.example.com/#job/42/run/99") == "99"


def test_extract_job_id_bare_numeric() -> None:
    assert extract_job_id("42") == "42"


def test_extract_run_id_bare_numeric() -> None:
    assert extract_run_id("99") == "99"


def test_extract_job_id_rejects_non_numeric_placeholder() -> None:
    with pytest.raises(ValueError, match="job_id_or_url"):
        extract_job_id("<UNKNOWN>")


def test_extract_run_id_rejects_non_numeric_placeholder() -> None:
    with pytest.raises(ValueError, match="run_id_or_url"):
        extract_run_id("<UNKNOWN>")


def test_extract_job_id_rejects_superscript_digit() -> None:
    # str.isdigit() returns True for "²" but int("²") still raises ValueError --
    # regression guard for validating via int() itself, not isdigit().
    with pytest.raises(ValueError, match="job_id_or_url"):
        extract_job_id("²")


def test_extract_job_id_accepts_leading_zeros() -> None:
    assert extract_job_id("007") == "007"


def test_extract_job_id_rejects_superscript_digit_after_marker() -> None:
    # _digits_after must only match ASCII decimal digits -- a superscript digit
    # right after the URL marker must not silently pass through unvalidated.
    with pytest.raises(ValueError, match="job_id_or_url"):
        extract_job_id("https://dbc.example.com/#job/²")


def test_extract_job_id_passes_through_negative_to_api() -> None:
    # int("-5") succeeds, so this isn't rejected here -- Databricks itself
    # returns a clean domain error for a nonexistent job ID (same as job 0),
    # same as the existing INVALID_PARAMETER_VALUE behavior for job 0.
    assert extract_job_id("-5") == "-5"
