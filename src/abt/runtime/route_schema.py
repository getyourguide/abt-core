"""Condition-comparison operators shared by workflow conditional-edge evaluation."""

from __future__ import annotations

#: Named comparison operators allowed on a workflow conditional edge's ``op:`` field.
CONDITION_OPERATORS = frozenset({"gt", "gte", "lt", "lte", "eq", "ne", "in", "not_in"})
