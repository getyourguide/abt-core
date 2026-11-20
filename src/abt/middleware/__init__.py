"""Declarative middleware registry and discovery."""

from __future__ import annotations

from abt.middleware.decorator import middleware, wrap_middleware
from abt.middleware.registry import (
    FactoryContext,
    MiddlewareFactory,
    all_middleware_names,
    get_middleware_factory,
    order_middleware,
    resolve_middleware,
)

__all__ = [
    "FactoryContext",
    "MiddlewareFactory",
    "all_middleware_names",
    "get_middleware_factory",
    "middleware",
    "order_middleware",
    "resolve_middleware",
    "wrap_middleware",
]
