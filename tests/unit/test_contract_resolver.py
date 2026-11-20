"""Tests for abt.runtime.contract_resolver."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

from abt.runtime.contract_resolver import inline_schema_to_model, resolve_contract


def test_resolve_contract_top_level(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "summary.py").write_text(
        """
from pydantic import BaseModel, Field

class SummaryResponse(BaseModel):
    summary: str
    confidence: float = Field(ge=0, le=1)
""",
        encoding="utf-8",
    )
    cls = resolve_contract("summary.SummaryResponse", contracts)
    assert issubclass(cls, BaseModel)
    assert cls.__name__ == "SummaryResponse"


def test_resolve_contract_nested_no_init_py(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    nested = contracts / "incident"
    nested.mkdir(parents=True)
    (nested / "triage.py").write_text(
        """
from pydantic import BaseModel

class TriageResult(BaseModel):
    severity: str
""",
        encoding="utf-8",
    )
    cls = resolve_contract("incident.triage.TriageResult", contracts)
    assert cls.__name__ == "TriageResult"


def test_resolve_contract_deep_nested(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    deep = contracts / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "c.py").write_text(
        """
from pydantic import BaseModel

class DeepModel(BaseModel):
    x: int
""",
        encoding="utf-8",
    )
    cls = resolve_contract("a.b.c.DeepModel", contracts)
    assert cls.model_validate({"x": 1}).x == 1


def test_resolve_contract_missing_file(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    with pytest.raises(ValueError, match="Contract module not found"):
        resolve_contract("missing.SomeClass", contracts)


def test_resolve_contract_class_not_found(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "foo.py").write_text("x = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not found"):
        resolve_contract("foo.Bar", contracts)


def test_resolve_contract_not_base_model(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "bad.py").write_text(
        """
class NotModel:
    pass
""",
        encoding="utf-8",
    )
    with pytest.raises(TypeError, match="not a Pydantic BaseModel"):
        resolve_contract("bad.NotModel", contracts)


def test_resolve_contract_no_dot_raises(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    with pytest.raises(ValueError, match="module.ClassName"):
        resolve_contract("SummaryResponse", contracts)


def test_resolve_contract_empty_raises(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    with pytest.raises(ValueError):
        resolve_contract("", contracts)


def test_resolve_contract_empty_class_name_raises(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    with pytest.raises(ValueError, match="module.ClassName"):
        resolve_contract("onlymodule.", contracts)


def test_resolve_contract_spec_without_loader_raises(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "m.py").write_text(
        "from pydantic import BaseModel\nclass C(BaseModel):\n    x: int\n",
        encoding="utf-8",
    )
    bad_spec = MagicMock()
    bad_spec.loader = None
    with patch("abt.runtime.contract_resolver.importlib.util.spec_from_file_location", return_value=bad_spec):
        with pytest.raises(RuntimeError, match="Cannot create import spec"):
            resolve_contract("m.C", contracts)


@pytest.mark.skipif(os.name == "nt", reason="symlink escape test is POSIX-oriented")
def test_resolve_contract_rejects_symlink_escape_outside_contracts(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mod.py").write_text(
        "from pydantic import BaseModel\nclass Escaped(BaseModel):\n    x: int\n",
        encoding="utf-8",
    )
    alias = contracts / "alias"
    try:
        alias.symlink_to(os.path.relpath(outside, contracts), target_is_directory=True)
    except OSError:
        pytest.skip("symlink not supported")
    with pytest.raises(ValueError, match="stay under"):
        resolve_contract("alias.mod.Escaped", contracts)


def test_resolve_contract_rejects_non_identifier_class_name(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "m.py").write_text(
        "from pydantic import BaseModel\nclass C(BaseModel):\n    x: int\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="valid Python identifier"):
        resolve_contract("m.not-an-identifier", contracts)


# ── inline_schema_to_model tests ──────────────────────────────────────────────


def test_inline_schema_flat_object() -> None:
    cls = inline_schema_to_model({"properties": {"message": {"type": "string"}, "score": {"type": "number"}}})
    assert issubclass(cls, BaseModel)
    inst = cls.model_validate({"message": "ok", "score": 0.9})
    assert inst.message == "ok"  # type: ignore[attr-defined]
    assert inst.score == 0.9  # type: ignore[attr-defined]


def test_inline_schema_rejects_completely_empty_schema() -> None:
    with pytest.raises(ValueError, match="is empty"):
        inline_schema_to_model({})


def test_inline_schema_rejects_explicit_empty_properties() -> None:
    """An explicit ``properties: {}`` gets its own message, distinct from the
    missing-wrapper case — the schema shape here is deliberate, just empty."""
    with pytest.raises(ValueError, match="declares 'properties' with zero fields"):
        inline_schema_to_model({"properties": {}})


def test_inline_schema_rejects_missing_properties_wrapper() -> None:
    """A top-level dict without a ``properties:`` wrapper must not silently build a
    schema-less model — that discards all structured output at runtime."""
    with pytest.raises(ValueError, match="did you forget the 'properties:' wrapper"):
        inline_schema_to_model(
            {
                "is_hard_question": {"type": "boolean", "description": "..."},
                "answer": {"type": "string", "description": "..."},
            }
        )


def test_inline_schema_all_fields_required_by_default() -> None:
    cls = inline_schema_to_model({"properties": {"message": {"type": "string"}, "score": {"type": "number"}}})
    with pytest.raises(ValueError):
        cls.model_validate({})  # both fields missing — must fail
    with pytest.raises(ValueError):
        cls.model_validate({"message": "ok"})  # score missing — must fail


def test_inline_schema_enum_field() -> None:
    cls = inline_schema_to_model(
        {"properties": {"event": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES", "COMMENT"]}}}
    )
    inst = cls.model_validate({"event": "APPROVE"})
    assert inst.event == "APPROVE"  # type: ignore[attr-defined]
    with pytest.raises(ValueError):
        cls.model_validate({"event": "INVALID"})


def test_inline_schema_optional_field_defaults_none() -> None:
    cls = inline_schema_to_model({"properties": {"note": {"type": "string"}}, "optional": ["note"]})
    inst = cls.model_validate({})
    assert inst.note is None  # type: ignore[attr-defined]


def test_inline_schema_optional_field_accepts_null() -> None:
    cls = inline_schema_to_model(
        {
            "properties": {"message": {"type": "string"}, "note": {"type": "string"}},
            "optional": ["note"],
        }
    )
    inst = cls.model_validate({"message": "ok", "note": None})
    assert inst.note is None  # type: ignore[attr-defined]


def test_inline_schema_array_field() -> None:
    cls = inline_schema_to_model({"properties": {"tags": {"type": "array", "items": {"type": "string"}}}})
    inst = cls.model_validate({"tags": ["a", "b"]})
    assert inst.tags == ["a", "b"]  # type: ignore[attr-defined]


def test_inline_schema_nested_object() -> None:
    cls = inline_schema_to_model(
        {
            "properties": {
                "meta": {
                    "type": "object",
                    "properties": {"version": {"type": "integer"}},
                }
            },
        }
    )
    inst = cls.model_validate({"meta": {"version": 3}})
    assert inst.meta.version == 3  # type: ignore[attr-defined]


def test_inline_schema_unknown_type_degrades_to_any() -> None:
    cls = inline_schema_to_model({"properties": {"blob": {"type": "exotic_future_type"}}, "optional": ["blob"]})
    inst = cls.model_validate({"blob": {"anything": True}})
    assert inst.blob == {"anything": True}  # type: ignore[attr-defined]


def test_inline_schema_title_used_as_class_name() -> None:
    cls = inline_schema_to_model({"title": "PRReviewResponse", "properties": {"x": {"type": "string"}}})
    assert cls.__name__ == "PRReviewResponse"


def test_inline_schema_rejects_non_mapping_properties() -> None:
    with pytest.raises(ValueError, match="properties.*must be a mapping"):
        inline_schema_to_model({"properties": ["field1", "field2"]})


def test_inline_schema_rejects_non_list_optional() -> None:
    with pytest.raises(ValueError, match="optional.*must be a list"):
        inline_schema_to_model({"properties": {}, "optional": True})


def test_inline_schema_non_dict_property_required_by_default() -> None:
    cls = inline_schema_to_model({"properties": {"bad": "not-a-dict"}})
    with pytest.raises(ValueError):
        cls.model_validate({})  # required by default — must fail


def test_inline_schema_non_dict_property_optional() -> None:
    cls = inline_schema_to_model({"properties": {"bad": "not-a-dict"}, "optional": ["bad"]})
    inst = cls.model_validate({"bad": {"anything": True}})
    assert inst.bad == {"anything": True}  # type: ignore[attr-defined]


def test_inline_schema_description_flows_to_field_metadata() -> None:
    cls = inline_schema_to_model({"properties": {"event": {"type": "string", "description": "Review decision"}}})
    field_info = cls.model_fields["event"]
    assert field_info.description == "Review decision"


def test_inline_schema_null_title_falls_back_to_name() -> None:
    cls = inline_schema_to_model(
        {"title": None, "properties": {"x": {"type": "string"}}},
        name="Fallback",
    )
    assert cls.__name__ == "Fallback"


def test_inline_schema_object_enum_values_degrade_to_any() -> None:
    cls = inline_schema_to_model({"properties": {"x": {"enum": [{"a": 1}, {"b": 2}]}}})
    inst = cls.model_validate({"x": {"a": 1}})
    assert inst.x == {"a": 1}  # type: ignore[attr-defined]


def test_inline_schema_non_list_enum_degrades_to_any() -> None:
    cls = inline_schema_to_model({"properties": {"x": {"enum": "AB"}}})
    inst = cls.model_validate({"x": "anything"})
    assert inst.x == "anything"  # type: ignore[attr-defined]


def test_inline_schema_non_dict_items_degrades_to_any() -> None:
    cls = inline_schema_to_model({"properties": {"x": {"type": "array", "items": "string"}}})
    inst = cls.model_validate({"x": ["a", "b"]})
    assert inst.x == ["a", "b"]  # type: ignore[attr-defined]


def test_resolve_contract_rejects_path_traversal_in_module(tmp_path: Path) -> None:
    contracts = tmp_path / "contracts"
    contracts.mkdir()
    with pytest.raises(ValueError, match="dot-separated"):
        resolve_contract("foo..bar.Evil", contracts)
    with pytest.raises(ValueError, match="dot-separated"):
        resolve_contract("x/y.Z", contracts)
    # Leading dot: ``.foo.Bar`` must not become an absolute ``/foo.py`` via naive replace.
    with pytest.raises(ValueError, match="dot-separated"):
        resolve_contract(".foo.Evil", contracts)
