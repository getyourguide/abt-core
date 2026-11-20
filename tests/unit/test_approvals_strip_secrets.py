"""Unit tests for ``strip_secrets`` — nested containers and Pydantic models (Q2).

``config_nonsecret_json`` is persisted to disk on every approval row. Any
``SecretStr`` inside a nested list, tuple, or Pydantic model field that
``strip_secrets`` fails to walk leaks into the sqlite approvals DB.
"""

from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, SecretStr

from abt.infra.approvals.store import strip_secrets


def _serialised_ok(scrubbed: dict) -> str:
    """Serialise via json to catch any remaining SecretStr-ish objects."""
    return json.dumps(scrubbed, sort_keys=True)


def test_strip_secrets_handles_top_level_secret() -> None:
    out = strip_secrets({"token": SecretStr("tok_123"), "name": "alice"})
    assert out == {"token": "<secret>", "name": "alice"}
    assert "tok_123" not in _serialised_ok(out)


def test_strip_secrets_walks_lists_of_secrets() -> None:
    out = strip_secrets(
        {
            "credentials": [SecretStr("a"), SecretStr("b"), "literal"],
            "name": "svc",
        }
    )
    assert out == {
        "credentials": ["<secret>", "<secret>", "literal"],
        "name": "svc",
    }
    assert "a" not in [v for v in out["credentials"] if v != "literal"]
    dumped = _serialised_ok(out)
    assert '"a"' not in dumped
    assert '"b"' not in dumped


def test_strip_secrets_walks_nested_dicts_and_tuples() -> None:
    payload = {
        "nested": {
            "rotate": (SecretStr("old"), SecretStr("new")),
            "comment": "rotation",
        }
    }
    out = strip_secrets(payload)
    assert out["nested"]["rotate"] == ("<secret>", "<secret>")
    assert out["nested"]["comment"] == "rotation"


def test_strip_secrets_walks_nested_dict_after_model_dump() -> None:
    """Real call path: adapters pass ``config.model_dump()`` (a plain dict
    tree where BaseModel values were already flattened).  Locks in that
    nested lists / dicts produced by ``model_dump()`` are walked fully."""

    class SubCreds(BaseModel):
        model_config = ConfigDict(extra="forbid")
        token: SecretStr
        label: str = "default"

    class MyConfig(BaseModel):
        model_config = ConfigDict(extra="forbid")
        primary: SubCreds
        backups: list[SubCreds]

    cfg = MyConfig(
        primary=SubCreds(token=SecretStr("primary_tok")),
        backups=[SubCreds(token=SecretStr("b1")), SubCreds(token=SecretStr("b2"), label="warm")],
    )

    out = strip_secrets(cfg.model_dump())
    dumped = _serialised_ok(out)
    for needle in ("primary_tok", "b1", "b2"):
        assert needle not in dumped, f"{needle!r} leaked into serialised config"

    assert out["primary"]["token"] == "<secret>"
    assert out["backups"][0]["token"] == "<secret>"
    assert out["backups"][1]["label"] == "warm"


def test_strip_secrets_walks_pydantic_model_values_inside_dict() -> None:
    """Defensive path: if a caller ever passes a dict that *contains* a
    ``BaseModel`` value (e.g. a dataclass field stored without calling
    ``model_dump()`` first), the walker must still scrub nested
    ``SecretStr`` fields rather than serialise the raw model.

    Exercises the ``isinstance(v, BaseModel)`` branch inside
    :func:`strip_secrets._walk` that the ``model_dump()``-first callers
    never hit but which defends against a future caller forgetting to
    dump.
    """

    class SubCreds(BaseModel):
        model_config = ConfigDict(extra="forbid")
        token: SecretStr
        label: str = "default"

    raw = {
        "primary": SubCreds(token=SecretStr("primary_tok")),  # BaseModel in dict
        "backups": [SubCreds(token=SecretStr("b1"))],  # BaseModel in list
        "note": "literal",
    }
    out = strip_secrets(raw)
    assert "primary_tok" not in _serialised_ok(out)
    assert "b1" not in _serialised_ok(out)
    assert out["primary"]["token"] == "<secret>"
    assert out["primary"]["label"] == "default"
    assert out["backups"][0]["token"] == "<secret>"
    assert out["note"] == "literal"
