"""Integration tests against the real ``pup`` binary and live Datadog credentials.

Schema-only tests need ``pup`` on PATH; the rest also need DD_API_KEY/DD_APP_KEY. Deliberately targets
the ``metrics`` domain: it's reachable with even a minimally-scoped app key (verified against
the credentials available during development, which carry only metrics_read/timeseries_query).
"""

from __future__ import annotations

import json
import os
import shutil

import pytest
from conftest import find_submodule, load_datadog_tools

pytestmark = pytest.mark.integration

_HAS_PUP = shutil.which("pup") is not None
_HAS_KEYS = bool(os.environ.get("DD_API_KEY")) and bool(os.environ.get("DD_APP_KEY"))

skip_no_pup = pytest.mark.skipif(not _HAS_PUP, reason="requires pup on PATH")

skip_unavailable = pytest.mark.skipif(
    not (_HAS_PUP and _HAS_KEYS),
    reason="requires pup on PATH and DD_API_KEY/DD_APP_KEY set",
)


class _EnvProfile:
    """Exercises the same credential path as production: get_credentials('datadog')."""

    def get_credentials(self, namespace: str) -> dict[str, str]:
        assert namespace == "datadog"
        return {
            "api_key": os.environ["DD_API_KEY"],
            "app_key": os.environ["DD_APP_KEY"],
            "site": os.environ.get("DD_SITE", "datadoghq.com"),
        }


@pytest.fixture(autouse=True)
def _load():
    load_datadog_tools()
    find_submodule("_spec.py").domain_spec.cache_clear()


@pytest.mark.external_live
@skip_unavailable
def test_live_metrics_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: _EnvProfile())
    tools = load_datadog_tools()

    # --filter narrows the result well below the truncation ceiling, so the response is
    # small enough to parse whole rather than needing to handle a truncated tail.
    out = tools.datadog_read.invoke(
        {"domain": "metrics", "command": "list", "arguments": ["--from=1h", "--filter=system.cpu.*"]}
    )

    assert "[ERROR]" not in out
    envelope = json.loads(out)
    assert envelope["status"] == "success"
    assert "truncated" in envelope["metadata"]


@pytest.mark.external_live
@skip_unavailable
def test_live_metrics_query_curated_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: _EnvProfile())
    tools = load_datadog_tools()

    out = tools.datadog_metrics_query.invoke({"query": "avg:system.cpu.user{*}", "start": "15m"})

    assert "[ERROR]" not in out
    assert json.loads(out)["status"] == "success"


@skip_unavailable
def test_live_read_refuses_a_write_command_before_any_network_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("abt.runtime_context.get_profile", lambda: _EnvProfile())
    tools = load_datadog_tools()

    out = tools.datadog_read.invoke({"domain": "monitors", "command": "delete", "arguments": ["1"]})

    assert out.startswith("[ERROR]")
    assert "datadog_write" in out


@skip_no_pup
def test_live_domain_triage_denylist_still_covers_dangerous_domains() -> None:
    """Enumerate every real domain and confirm each is triaged: denied, or spec-resolvable.

    A renamed or newly added dangerous domain (another `api`-shaped escape hatch) should fail
    this test loudly rather than silently slip through the denylist.
    """
    spec_mod = find_submodule("_spec.py")
    policy_mod = find_submodule("_policy.py")

    domains = spec_mod.domain_names()
    assert len(domains) > 50, "sanity check: domain listing looks wrong"

    untriaged = []
    for domain in domains:
        if policy_mod.is_denied_domain(domain):
            continue
        try:
            spec_mod.domain_spec(domain)
        except spec_mod.SpecError as exc:
            untriaged.append((domain, str(exc)))

    assert not untriaged, f"domains not denied and not spec-resolvable: {untriaged}"


@skip_no_pup
def test_live_no_unreviewed_read_only_mutation_names() -> None:
    """Commands pup labels read-only but whose names read as mutations must be reclassified or reviewed.

    This list is the review: a new pup release adding another mislabelled mutation fails here.
    """
    spec_mod = find_submodule("_spec.py")
    policy_mod = find_submodule("_policy.py")
    verbs = ("create", "update", "delete", "remove", "mute", "restore", "clone", "set-", "batch-update")

    suspicious = []
    for domain in spec_mod.domain_names():
        if policy_mod.is_denied_domain(domain):
            continue
        for cmd in spec_mod.list_commands(spec_mod.domain_spec(domain)):
            if policy_mod.classify(cmd) == "read" and any(v in cmd["full_path"] for v in verbs):
                suspicious.append(cmd["full_path"])

    assert not suspicious, f"read-classified commands that look like mutations: {suspicious}"
