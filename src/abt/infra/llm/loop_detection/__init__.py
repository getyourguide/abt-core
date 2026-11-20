"""Loop detection — settings, detectors, and LangChain middleware.

Middleware exports are lazy (PEP 562) to avoid pulling in langchain.agents at
import time — only config/detectors/message_parsing are eagerly loaded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from abt.infra.llm.loop_detection.config import (
    LoopDetectionSettings,
    PerDetectorSettings,
    resolve_loop_detection_settings,
)
from abt.infra.llm.loop_detection.detectors import DetectorEngine

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "LoopDetectionMiddleware": ("abt.infra.llm.loop_detection.middleware", "LoopDetectionMiddleware"),
    "build_loop_detection_middleware": ("abt.infra.llm.loop_detection.middleware", "build_loop_detection_middleware"),
}


def __getattr__(name: str) -> Any:
    try:
        module_name, attr = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    import importlib

    module = importlib.import_module(module_name)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


if TYPE_CHECKING:
    from abt.infra.llm.loop_detection.middleware import (
        LoopDetectionMiddleware,
        build_loop_detection_middleware,
    )

__all__ = [
    "DetectorEngine",
    "LoopDetectionMiddleware",
    "LoopDetectionSettings",
    "PerDetectorSettings",
    "build_loop_detection_middleware",
    "resolve_loop_detection_settings",
]
