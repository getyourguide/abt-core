"""Pure unit tests for the authorization policy — no subprocess, no I/O."""

from __future__ import annotations

import pytest
from conftest import find_submodule, load_datadog_tools


@pytest.fixture(autouse=True)
def _load():
    load_datadog_tools()


def _policy():
    return find_submodule("_policy.py")


@pytest.mark.parametrize(
    "domain",
    [
        "api",
        "acp",
        "alias",
        "auth",
        "agent",
        "completions",
        "extension",
        "runbooks",
        "skills",
        "api-keys",
        "app-keys",
        "authn-mappings",
        "organizations",
        "users",
        "data-deletion",
        "setup",
        "snapshots",
        "format",
    ],
)
def test_denied_domains(domain: str) -> None:
    assert _policy().is_denied_domain(domain) is True


def test_non_denied_domain_passes() -> None:
    assert _policy().is_denied_domain("metrics") is False


@pytest.mark.parametrize("read_only_value", [True])
def test_classify_read_only_true_is_read(read_only_value) -> None:
    assert _policy().classify({"read_only": read_only_value}) == "read"


@pytest.mark.parametrize("read_only_value", [False, None, "true", 1, "True"])
def test_classify_fails_closed_to_write(read_only_value) -> None:
    """Anything other than the literal boolean True is treated as a write."""
    assert _policy().classify({"read_only": read_only_value}) == "write"


def test_classify_missing_key_fails_closed_to_write() -> None:
    assert _policy().classify({}) == "write"


@pytest.mark.parametrize(
    "tokens",
    [
        ["--output=json"],
        ["--output", "json"],
        ["--agent"],
        ["--no-agent"],
        ["--no-envelope"],
        ["--jq=.data"],
        ["--org=acme"],
        ["--yes"],
    ],
)
def test_blocked_global_flag_exact_match(tokens: list[str]) -> None:
    assert _policy().blocked_global_flag(tokens) is not None


@pytest.mark.parametrize(
    "tokens",
    [
        ["-o", "table"],
        ["-otable"],
        ["-o=table"],
        ["-y"],
        ["-yo", "table"],
    ],
)
def test_blocked_global_flag_catches_short_aliases(tokens: list[str]) -> None:
    """pup gives --output/--yes the short aliases -o/-y, which can cluster with a value (-otable, -yo table)."""
    assert _policy().blocked_global_flag(tokens) is not None


def test_blocked_global_flag_short_form_does_not_false_positive() -> None:
    assert _policy().blocked_global_flag(["-5m"]) is None
    assert _policy().blocked_global_flag(["-h"]) is None


def test_blocked_global_flag_does_not_false_positive_on_similar_name() -> None:
    """--org-id must not be caught by the --org guard (exact-name match, not prefix)."""
    assert _policy().blocked_global_flag(["--org-id=5"]) is None


def test_blocked_global_flag_none_when_clean() -> None:
    assert _policy().blocked_global_flag(["--query=foo", "--from=1h"]) is None


def test_unknown_flag_detects_and_suggests() -> None:
    entry = {"flags": [{"name": "--from"}, {"name": "--limit"}]}
    result = _policy().unknown_flag(entry, ["--froma=1h"])
    assert result is not None
    name, suggestion = result
    assert name == "--froma"
    assert suggestion == "--from"


def test_unknown_flag_none_when_all_known() -> None:
    entry = {"flags": [{"name": "--from"}, {"name": "--limit"}]}
    assert _policy().unknown_flag(entry, ["--from=1h", "--limit=10"]) is None


def test_unknown_flag_rejected_when_entry_declares_no_flags() -> None:
    """A command that declares no flags accepts none, global flags included."""
    result = _policy().unknown_flag({"flags": []}, ["--jq=.data"])
    assert result == ("--jq", None)


def test_unknown_flag_ignores_positional_values() -> None:
    assert _policy().unknown_flag({"flags": []}, ["12345678", "-1"]) is None


@pytest.mark.parametrize(
    "full_path",
    [
        "security findings mute",
        "llm-obs datasets batch-update",
        "llm-obs datasets clone",
        "llm-obs datasets restore",
        "rum playlists sessions bulk-remove",
        "apm adaptive-sampling set-allotment",
    ],
)
def test_classify_reclassifies_mutations_that_pup_labels_read_only(full_path: str) -> None:
    """pup 2.4.1 labels these read_only: true, and its own --read-only guard trusts that label."""
    assert _policy().classify({"full_path": full_path, "read_only": True}) == "write"


def test_classify_catches_a_mislabel_pup_has_not_shipped_yet() -> None:
    """The rule is on the command name, so a later pup release adding another mislabelled mutation is covered."""
    assert _policy().classify({"full_path": "widgets frobnicate delete", "read_only": True}) == "write"
    assert _policy().classify({"full_path": "widgets bulk-update-items", "read_only": True}) == "write"


@pytest.mark.parametrize(
    "full_path",
    [
        "security findings search",
        "reference-tables batch-query",
        "rum replay segments get",
        "security rules bulk-export",
        "llm-obs datasets list",
        "monitors settings get",
        "logs search",
    ],
)
def test_classify_keeps_genuine_reads_as_reads(full_path: str) -> None:
    assert _policy().classify({"full_path": full_path, "read_only": True}) == "read"


def test_classify_ignores_mutating_words_in_the_domain_name() -> None:
    assert _policy().classify({"full_path": "set-things list", "read_only": True}) == "read"


@pytest.mark.parametrize("token", ["-n", "-q=x", "-limit"])
def test_unknown_flag_rejects_short_flags(token: str) -> None:
    """Short flags are rejected, not only unknown long ones."""
    entry = {"flags": [{"name": "--limit"}]}
    result = _policy().unknown_flag(entry, [token])
    assert result is not None
    assert result[0] == token.split("=")[0]


@pytest.mark.parametrize("token", ["-5m", "-1", "-", "12345678"])
def test_unknown_flag_treats_numeric_dash_tokens_as_values(token: str) -> None:
    assert _policy().unknown_flag({"flags": [{"name": "--limit"}]}, [token]) is None


@pytest.mark.parametrize("token", ["--file", "--file=/etc/passwd", "--output-file=/tmp/x"])
def test_read_blocked_flag_catches_local_file_flags(token: str) -> None:
    assert _policy().read_blocked_flag(["--query=x", token]) is not None


def test_read_blocked_flag_none_when_clean() -> None:
    assert _policy().read_blocked_flag(["--query=x", "--file-name-filter=y"]) is None
