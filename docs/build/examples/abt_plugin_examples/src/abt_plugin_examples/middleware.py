"""``abt.middleware`` example: log the character length of every model response.

Registered under ``response_length_logger`` — add it to an agent's
``middleware:`` list to see one log line per model turn. A genuine building
block for spotting truncated or suspiciously short responses in production.

The logger name is ``abt.plugin_examples.middleware``, not ``__name__``
(``abt_plugin_examples.middleware``): the per-run file log (``logs/abt.log``)
captures ``abt.*`` at INFO/DEBUG. A logger outside that namespace reaches it at
INFO+ on CLI runs, but not at all when abt is embedded via the SDK (the handler
then attaches to the ``"abt"`` logger only).
"""

from __future__ import annotations

from typing import Any

from langchain.agents.middleware import AgentMiddleware

from abt.log import get_logger

logger = get_logger("abt.plugin_examples.middleware")


class ResponseLengthLoggerMiddleware(AgentMiddleware):
    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        text = getattr(last, "content", "") or ""
        logger.info("response_length_logger: %d chars", len(str(text)))
        return None


def response_length_logger_factory(config: dict[str, Any], ctx: Any) -> list[Any]:
    return [ResponseLengthLoggerMiddleware()]


__all__ = ["ResponseLengthLoggerMiddleware", "response_length_logger_factory"]
