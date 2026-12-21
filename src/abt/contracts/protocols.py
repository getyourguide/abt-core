"""Consolidated extension Protocols (no abt.* runtime imports).

All provider/extension contracts live here so downstream packages depend on
``abt.contracts`` alone, never on ``abt.sdk``, ``abt.retrievers``, etc.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from abt.contracts.types import DoctorAgent, RunResult

if TYPE_CHECKING:
    from pydantic import BaseModel


@runtime_checkable
class SourceProvider(Protocol):
    """Fetches external data as workflow source."""

    def fetch(
        self,
        *,
        credentials: dict[str, str],
        config: dict[str, Any],
    ) -> str:
        """Return rendered source payload."""
        ...


@runtime_checkable
class ExposureDispatcher(Protocol):
    """Sends agent results to an external system."""

    def send(
        self,
        *,
        result: RunResult,
        config: dict[str, Any],
        credentials: dict[str, str],
    ) -> Any:
        """Send result to destination (may be a coroutine)."""
        ...


@runtime_checkable
class ContextProvider(Protocol):
    """Fetches reference documents for agent prompts."""

    def fetch(self, *, ref: Any, project_root: Path) -> str:
        """Return resolved body text."""
        ...

    def source_string(self, ref: Any) -> str:
        """Human-readable source label for manifests."""
        ...


@runtime_checkable
class RetrieverProvider(Protocol):
    """Fetches dynamic context via search/RAG at runtime."""

    def retrieve(
        self,
        *,
        query: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        """Return formatted search results as a string."""
        ...


@runtime_checkable
class TransformerProvider(Protocol):
    """Post-agent output shaping / guardrails."""

    def transform(
        self,
        *,
        text: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        """Return transformed text. Raise to block output."""
        ...


@runtime_checkable
class SingularTestRunner(Protocol):
    """Contract for singular test runners discovered by entry point."""

    top_level_key: str

    def parse(self, raw: dict[str, Any], path: Path) -> BaseModel:
        """Parse one singular test file payload into a Pydantic model."""

    async def run(
        self,
        spec: BaseModel,
        *,
        factory: Any,
        run_results_dir: Path | None = None,
        project_config: Any | None = None,
        fail_fast: bool = False,
        project_root: Path | None = None,
    ) -> list[Any]:
        """Execute parsed singular test spec and return report rows."""


@runtime_checkable
class DoctorRule(Protocol):
    """Diagnostic rule for ``abt doctor`` (discovered via ``abt.doctor_rules``)."""

    name: str
    description: str

    def evaluate(self, *, project_root: Path, config: Any) -> Any:
        """Return diagnostic result."""
        ...


class SelectedDoctorRule(DoctorRule, Protocol):
    """A :class:`DoctorRule` that follows ``abt doctor``'s agent selection (``-s`` / ``--tag``).

    When a rule defines ``evaluate_selected``, abt calls it *instead of* ``evaluate`` with the
    agents actually being checked; it detects the hook by method, so this is a typing aid and is
    not ``runtime_checkable``. ``evaluate`` must still exist: abt only loads a rule that has it,
    and an abt release without this hook calls nothing else (returning ``[]`` there leaves the
    rule inert).
    """

    def evaluate_selected(self, *, project_root: Path, config: Any, agents: Sequence[DoctorAgent]) -> Any:
        """Return diagnostic result for *agents* only."""
        ...


@runtime_checkable
class MCPLoader(Protocol):
    """Loader for MCP server descriptors (``abt.mcp_loaders`` entry point)."""

    def load(self, *, config: dict[str, Any], project_root: Path) -> Any:
        """Return MCP descriptor(s)."""
        ...


__all__ = [
    "ContextProvider",
    "DoctorRule",
    "ExposureDispatcher",
    "MCPLoader",
    "RetrieverProvider",
    "SelectedDoctorRule",
    "SingularTestRunner",
    "SourceProvider",
    "TransformerProvider",
]
