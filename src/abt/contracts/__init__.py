"""``abt.contracts`` — universal dependency floor for the abt framework.

This package contains **only** types, protocols, and registry abstractions.
It must never import any other ``abt.*`` subpackage (enforced by import-linter).

Allowed dependencies: stdlib, pydantic, msgspec.
"""

from __future__ import annotations

from abt.contracts.confirmation import (
    ConfirmationDecision,
    ConfirmationGate,
    ConfirmationPolicy,
    ConfirmationRequest,
    current_confirmation_gate,
)
from abt.contracts.events import (
    Event,
    EventBus,
    emit,
    event_bus_scope_cm,
    get_event_bus,
)
from abt.contracts.handlers import (
    AgentHandlerDefaults,
    HandlerInitParam,
    HandlerResource,
    HandlerUseSiteRef,
    ProjectHandlersConfig,
    RunLifecycleHandlers,
)
from abt.contracts.protocols import (
    ContextProvider,
    DoctorRule,
    ExposureDispatcher,
    MCPLoader,
    RetrieverProvider,
    SelectedDoctorRule,
    SingularTestRunner,
    SourceProvider,
    TransformerProvider,
)
from abt.contracts.registry import (
    DuplicateProviderError,
    PluginRegistry,
    TwoLayerRegistry,
    discover_entrypoint_plugins,
    discover_project_plugins,
    entrypoints_snapshot,
    resolve_first_match,
)
from abt.contracts.sinks import RunOutputSink
from abt.contracts.steering import (
    STEER_MARKER,
    SteeringChannel,
    SteeringMessage,
    SteeringRelay,
    current_steering_channel,
    is_steerable,
    set_steering_relay,
    steer,
    steering_scope,
)
from abt.contracts.tools import (
    PACKAGE_ORIGIN_PREFIX,
    PROJECT_TOOL_ORIGIN,
    ToolImportFailure,
    ToolResource,
    package_origin,
)
from abt.contracts.types import DoctorAgent, RunResult, RunStop

__all__ = [
    "PACKAGE_ORIGIN_PREFIX",
    "PROJECT_TOOL_ORIGIN",
    "STEER_MARKER",
    "AgentHandlerDefaults",
    "ConfirmationDecision",
    "ConfirmationGate",
    "ConfirmationPolicy",
    "ConfirmationRequest",
    "ContextProvider",
    "DoctorAgent",
    "DoctorRule",
    "DuplicateProviderError",
    "Event",
    "EventBus",
    "ExposureDispatcher",
    "HandlerInitParam",
    "HandlerResource",
    "HandlerUseSiteRef",
    "MCPLoader",
    "PluginRegistry",
    "ProjectHandlersConfig",
    "RetrieverProvider",
    "RunLifecycleHandlers",
    "RunOutputSink",
    "RunResult",
    "RunStop",
    "SelectedDoctorRule",
    "SingularTestRunner",
    "SourceProvider",
    "SteeringChannel",
    "SteeringMessage",
    "SteeringRelay",
    "ToolImportFailure",
    "ToolResource",
    "TransformerProvider",
    "TwoLayerRegistry",
    "current_confirmation_gate",
    "current_steering_channel",
    "discover_entrypoint_plugins",
    "discover_project_plugins",
    "emit",
    "entrypoints_snapshot",
    "event_bus_scope_cm",
    "get_event_bus",
    "is_steerable",
    "package_origin",
    "resolve_first_match",
    "set_steering_relay",
    "steer",
    "steering_scope",
]
