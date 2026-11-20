"""Rubric self-evaluation middleware bridge.

Wraps :class:`deepagents.RubricMiddleware` with validated :class:`RubricSettings`.
Follows the same pattern as :mod:`abt.infra.compaction`.

:class:`~deepagents.RubricMiddleware` only grades when ``state["rubric"]``
is present on invocation -- with no caller ever setting it, the middleware is
a permanent no-op. Agent configs describe *what* a rubric should check, not
*when* to seed state, so this module also builds an optional seeding
middleware (:class:`_StaticRubricSeedMiddleware`) that injects a static
``rubric`` config key into state before the grader ever inspects it.
"""

from __future__ import annotations

import sys
import threading
from typing import TYPE_CHECKING, Annotated, Any

from langchain.agents.middleware.types import AgentMiddleware
from pydantic import AfterValidator, Field

from abt.infra._middleware_bridge import MiddlewareSettings, OptionalText
from abt.log import get_logger

if TYPE_CHECKING:
    from langchain.agents.middleware.types import AgentState
    from langgraph.runtime import Runtime

logger = get_logger(__name__)

#: Config value meaning "no truncation" for ``max_transcript_messages`` /
#: ``max_transcript_chars_per_message`` -- skips the usual clamp range and maps
#: to an effectively unbounded cap on the patched deepagents constants.
UNLIMITED_TRANSCRIPT_CAP = -1


def _cap(lo: int, hi: int) -> Any:
    def _check(value: int | None) -> int | None:
        if value is None or value == UNLIMITED_TRANSCRIPT_CAP or lo <= value <= hi:
            return value
        raise ValueError(f"must be between {lo} and {hi}, or {UNLIMITED_TRANSCRIPT_CAP} for no limit")

    return AfterValidator(_check)


class RubricSettings(MiddlewareSettings):
    """Declared ``rubric`` middleware config."""

    max_iterations: int = Field(3, ge=1, le=20)
    grader_model_id: OptionalText = None
    grader_system_prompt: OptionalText = None
    rubric: OptionalText = None
    max_transcript_messages: Annotated[int | None, _cap(1, 200)] = None
    max_transcript_chars_per_message: Annotated[int | None, _cap(500, 50_000)] = None


class _StaticRubricSeedMiddleware(AgentMiddleware):
    """Seeds a fixed ``rubric`` string into state before the grader runs.

    Lets an agent config declare a rubric once (``middleware: [{rubric: {rubric: "..."}}]``)
    instead of requiring every caller to pass ``state["rubric"]`` on invocation.
    Only sets the key when absent, so a caller-supplied rubric still wins.

    Must subclass :class:`~langchain.agents.middleware.types.AgentMiddleware` --
    ``create_agent`` detects hook overrides via ``type(m).before_agent is not
    AgentMiddleware.before_agent`` and reads ``m.name``/``m.tools``/
    ``m.transformers`` unconditionally while wiring the graph, so a plain
    duck-typed class raises ``AttributeError`` at graph-build time instead of
    silently no-op'ing.
    """

    def __init__(self, rubric: str) -> None:
        super().__init__()
        self._rubric = rubric

    def before_agent(self, state: AgentState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        if "rubric" in state:
            return None
        return {"rubric": self._rubric}

    async def abefore_agent(self, state: AgentState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        return self.before_agent(state, runtime)


#: Guards the module-constant patch window in ``_BoundedRubricMiddleware._build_grader_payload``
#: so two graders grading concurrently on different OS threads can't interleave their caps.
_TRANSCRIPT_CAP_LOCK = threading.Lock()


def _make_bounded_rubric_middleware_class(base: Any) -> Any:
    """Build a :class:`~deepagents.RubricMiddleware` subclass with a configurable transcript cap.

    ``RubricMiddleware._build_grader_payload`` calls the module-level
    ``_build_grader_transcript``, which truncates each message to a hardcoded
    ``_MAX_TRANSCRIPT_CHARS_PER_MESSAGE`` (4_000 chars, as of deepagents 0.7.5) and
    keeps only the last ``_MAX_TRANSCRIPT_MESSAGES`` (30). Neither is exposed as an
    ``__init__`` kwarg, so a long final answer (e.g. a markdown report with tables)
    gets silently cut off mid-sentence before the grader ever sees it -- the grader
    then reports the answer as incomplete/truncated even though the agent produced
    a complete one.

    ``_build_grader_payload`` is synchronous and calls the module function directly
    (not via ``self``), so there is no override point other than reaching into the
    module. We monkeypatch the two constants for the duration of that synchronous
    call only, then restore them -- safe under asyncio's cooperative scheduling
    since the method contains no ``await``, and safe under real OS-thread
    concurrency because ``_TRANSCRIPT_CAP_LOCK`` serializes the patch window
    across every bounded instance in the process.
    """

    class _BoundedRubricMiddleware(base):  # type: ignore[misc]
        def __init__(
            self,
            *,
            max_transcript_messages: int,
            max_transcript_chars_per_message: int,
            **kwargs: Any,
        ) -> None:
            super().__init__(**kwargs)
            self._max_transcript_messages = (
                sys.maxsize if max_transcript_messages == UNLIMITED_TRANSCRIPT_CAP else max_transcript_messages
            )
            self._max_transcript_chars_per_message = (
                sys.maxsize
                if max_transcript_chars_per_message == UNLIMITED_TRANSCRIPT_CAP
                else max_transcript_chars_per_message
            )

        def _build_grader_payload(self, state: Any, iteration: int, correction: str | None = None) -> str:
            from deepagents.middleware import rubric as _deepagents_rubric

            with _TRANSCRIPT_CAP_LOCK:
                orig_messages = _deepagents_rubric._MAX_TRANSCRIPT_MESSAGES
                orig_chars = _deepagents_rubric._MAX_TRANSCRIPT_CHARS_PER_MESSAGE
                _deepagents_rubric._MAX_TRANSCRIPT_MESSAGES = self._max_transcript_messages
                _deepagents_rubric._MAX_TRANSCRIPT_CHARS_PER_MESSAGE = self._max_transcript_chars_per_message
                try:
                    return super()._build_grader_payload(state, iteration, correction)  # type: ignore[no-any-return]
                finally:
                    _deepagents_rubric._MAX_TRANSCRIPT_MESSAGES = orig_messages
                    _deepagents_rubric._MAX_TRANSCRIPT_CHARS_PER_MESSAGE = orig_chars

    return _BoundedRubricMiddleware


def build_rubric_middleware(settings: RubricSettings, *, model: Any) -> list[Any]:
    """Instantiate :class:`~deepagents.RubricMiddleware` with resolved settings."""
    try:
        from deepagents import RubricMiddleware
    except ImportError:  # pragma: no cover
        logger.warning("Rubric middleware is configured but deepagents >= 0.6.5 is not installed.")
        return []

    kwargs: dict[str, Any] = {
        "model": model,
        "max_iterations": settings.max_iterations,
    }
    if settings.grader_system_prompt is not None:
        kwargs["system_prompt"] = settings.grader_system_prompt

    middleware: list[Any] = []
    if settings.rubric is not None:
        middleware.append(_StaticRubricSeedMiddleware(settings.rubric))

    if settings.max_transcript_messages is None and settings.max_transcript_chars_per_message is None:
        middleware.append(RubricMiddleware(**kwargs))
    else:
        bounded_cls = _make_bounded_rubric_middleware_class(RubricMiddleware)
        middleware.append(
            bounded_cls(
                max_transcript_messages=settings.max_transcript_messages or 30,
                max_transcript_chars_per_message=settings.max_transcript_chars_per_message or 4_000,
                **kwargs,
            )
        )
    return middleware
