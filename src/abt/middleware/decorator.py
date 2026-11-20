"""Decorator for project-local middleware classes."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from abt.middleware.registry import FactoryContext, MiddlewareFactory


def middleware(
    name: str,
    *,
    must_precede: list[str] | None = None,
    must_follow: list[str] | None = None,
    valid_keys: frozenset[str] | None = None,
    config_model: type[Any] | None = None,
) -> Any:
    """Mark a class or factory function as middleware (builtin or project-local).

    *config_model* (a pydantic model, ideally ``extra="forbid"``) validates the declaration's
    config at ``abt compile`` and is what the factory receives; its field names become the
    valid keys. Without it, *valid_keys* (if given) only rejects unknown keys.

    Usage::

        @middleware("rate_limiter")
        class RateLimiterMiddleware:
            def __init__(self, config: dict, ctx):
                self.max_rpm = config.get("max_rpm", 60)

            async def abefore_model(self, state, runtime):
                ...
    """

    def _decorator(obj: Any) -> Any:
        obj.__abt_middleware_name__ = name
        obj.__abt_middleware_must_precede__ = must_precede or []
        obj.__abt_middleware_must_follow__ = must_follow or []
        obj.__abt_middleware_valid_keys__ = (
            frozenset(config_model.model_fields) if config_model is not None else valid_keys
        )
        obj.__abt_middleware_config_model__ = config_model
        return obj

    return _decorator


def wrap_middleware(
    name: str,
    cls: type,
    *,
    valid_keys: frozenset[str] | None = None,
    must_precede: list[str] | None = None,
    must_follow: list[str] | None = None,
    build: Callable[[dict[str, Any], FactoryContext], list[Any]] | None = None,
) -> MiddlewareFactory:
    """Register an existing middleware class (e.g. a LangChain ``AgentMiddleware``
    subclass) as an abt middleware, with no hand-written factory function.

    Usage (module-level assignment required — this is what a project-local
    ``providers/*.py``/``middlewares/*.py`` file or entry point discovers)::

        from langchain.agents.middleware import SummarizationMiddleware
        from abt.middleware import wrap_middleware

        summarization = wrap_middleware(
            "summarization",
            SummarizationMiddleware,
            valid_keys=frozenset({"max_tokens_before_summary", "messages_to_keep"}),
        )

    Default construction is ``cls(**config)`` — the YAML config keys become
    keyword arguments. Pass *build* for a class whose constructor needs
    something from :class:`FactoryContext` (e.g. the resolved model via
    ``ctx.get_model``) instead of just the declared config.
    """
    factory = build or (lambda config, _ctx: [cls(**config)])
    return middleware(name, must_precede=must_precede, must_follow=must_follow, valid_keys=valid_keys)(factory)
