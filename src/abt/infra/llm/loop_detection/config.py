"""Loop-detection settings resolution (project + agent merge choke point)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, TypeAdapter

from abt.infra._middleware_bridge import MiddlewareSettings, OptionalText
from abt.infra.llm.loop_detection_handlers import LoopHandlerMode, OnCriticalMode
from abt.infra.llm.loop_reflection import ReflectionSettings

_DETECTOR_NAMES = (
    "generic_repeat",
    "poll_no_progress",
    "ping_pong",
    "tool_error_repeat",
    "empty_tool_output",
    "same_tool_repeat",
    "same_tool_repeat_any_args",
)


@dataclass(frozen=True)
class PerDetectorSettings:
    """Optional per-detector overrides (inherit global when unset)."""

    warn_threshold: int | None = None
    critical_threshold: int | None = None
    on_warning: LoopHandlerMode | None = None
    on_critical: OnCriticalMode | None = None


#: Detectors that measure size rather than repetition; ``rollback`` is meaningless for them.
_SIZE_DETECTORS = frozenset({"thread_chars"})


@dataclass(frozen=True)
class LoopDetectionSettings:
    """Resolved loop-detection options (attached to :class:`~abt.runtime.AgentConfig`)."""

    enabled: bool = True
    warn_threshold: int = 5
    critical_threshold: int = 10
    on_warning: LoopHandlerMode = "advise"
    on_critical: OnCriticalMode = "terminate"
    reflection: ReflectionSettings | None = None
    generic_repeat: bool = True
    poll_no_progress: bool = True
    ping_pong: bool = True
    tool_error_repeat: bool = True
    empty_tool_output: bool = True
    same_tool_repeat: bool = True
    #: Opt-in: unlike ``same_tool_repeat``, does not exempt calls with all-distinct
    #: args (that exemption is deliberate — see ``test_same_tool_repeat_skips_diverse_args_fanout``
    #: — since varied-argument exploration is normal for search-heavy agents). This is a
    #: higher-threshold backstop for the case that exemption misses: a tool cycled many times
    #: across separate turns with genuinely varied args but no apparent resolution, still
    #: short of the hard ``recursion_limit`` crash. Off by default; enable and tune via
    #: ``loop_detection.detectors.same_tool_repeat_any_args`` in the agent/project ``middleware:`` config.
    same_tool_repeat_any_args: bool = False
    thread_chars_threshold: int | None = None
    detector_thresholds: dict[str, PerDetectorSettings] = field(default_factory=dict)

    def thresholds_for(self, detector: str) -> tuple[int, int]:
        """Return ``(warn_threshold, critical_threshold)`` for *detector*."""
        override = self.detector_thresholds.get(detector)
        warn = self.warn_threshold if override is None or override.warn_threshold is None else override.warn_threshold
        critical = (
            self.critical_threshold
            if override is None or override.critical_threshold is None
            else override.critical_threshold
        )
        if critical <= warn:
            critical = warn + 1
        return warn, critical

    def on_warning_for(self, detector: str) -> LoopHandlerMode:
        """Return warn handler mode for *detector* (per-detector override wins)."""
        override = self.detector_thresholds.get(detector)
        if override is not None and override.on_warning is not None:
            return override.on_warning
        # An inherited ``rollback`` cannot apply to a size limit: there is no repeated step to roll back to.
        if detector in _SIZE_DETECTORS and self.on_warning == "rollback":
            return "advise"
        return self.on_warning

    def on_critical_for(self, detector: str) -> OnCriticalMode:
        """Return critical handler mode for *detector* (per-detector override wins)."""
        override = self.detector_thresholds.get(detector)
        if override is not None and override.on_critical is not None:
            return override.on_critical
        # The size detector's own message says "summarise findings before stopping", so it gets the answer path.
        if detector in _SIZE_DETECTORS and self.on_critical == "rollback":
            return "synthesize"
        return self.on_critical


DetectorName = Literal[
    "generic_repeat",
    "poll_no_progress",
    "ping_pong",
    "tool_error_repeat",
    "empty_tool_output",
    "same_tool_repeat",
    "same_tool_repeat_any_args",
]


def _normalize_mode(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower() or None
    return value


WarnMode = Annotated[LoopHandlerMode, BeforeValidator(_normalize_mode)]
CriticalMode = Annotated[OnCriticalMode, BeforeValidator(_normalize_mode)]
#: Per-detector override: blank means "inherit the global mode".
OptionalWarnMode = Annotated[LoopHandlerMode | None, BeforeValidator(_normalize_mode)]
OptionalCriticalMode = Annotated[OnCriticalMode | None, BeforeValidator(_normalize_mode)]


class ReflectionConfig(MiddlewareSettings):
    """``loop_detection.reflection`` — options for ``on_warning/on_critical: reflect``."""

    model: OptionalText = None
    max_tokens: int = Field(1024, ge=1)
    temperature: float | None = None
    max_context_messages: int = Field(15, ge=1)
    max_context_chars: int | None = Field(50_000, ge=1)
    include_tool_results: bool = True
    system_prompt: OptionalText = None


class DetectorConfig(MiddlewareSettings):
    """``loop_detection.detectors.<name>`` as a mapping; unset fields inherit the global value."""

    enabled: bool | None = None
    warn_threshold: int | None = Field(None, ge=1)
    critical_threshold: int | None = Field(None, ge=1)
    on_warning: OptionalWarnMode = None
    on_critical: OptionalCriticalMode = None


class LoopDetectionConfig(MiddlewareSettings):
    """Declared ``loop_detection`` middleware config."""

    warn_threshold: int = Field(5, ge=1)
    critical_threshold: int = Field(10, ge=1)
    on_warning: WarnMode = "advise"
    on_critical: CriticalMode = "terminate"
    thread_chars_threshold: int | None = Field(None, ge=1)
    reflection: ReflectionConfig | None = None
    #: Per-mechanism ``synthesis_model`` override; parsed by the factory.
    synthesis_model: dict[str, Any] | None = None
    #: ``<detector>: bool`` toggles, or a :class:`DetectorConfig` mapping for per-detector overrides.
    detectors: dict[DetectorName, bool | DetectorConfig] = Field(default_factory=dict)

    def to_settings(self) -> LoopDetectionSettings:
        flags: dict[str, bool] = {}
        overrides: dict[str, PerDetectorSettings] = {}
        for name in _DETECTOR_NAMES:
            entry = self.detectors.get(name)  # type: ignore[call-overload]
            default = _DETECTOR_DEFAULT_ENABLED[name]
            if isinstance(entry, DetectorConfig):
                # Naming a detector with a mapping turns it on (how opt-in detectors are enabled).
                flags[name] = True if entry.enabled is None else entry.enabled
                per = PerDetectorSettings(
                    warn_threshold=entry.warn_threshold,
                    critical_threshold=entry.critical_threshold,
                    on_warning=entry.on_warning,
                    on_critical=entry.on_critical,
                )
                if per != PerDetectorSettings():
                    overrides[name] = per
            else:
                flags[name] = default if entry is None else entry
        reflection = ReflectionSettings(**self.reflection.model_dump()) if self.reflection is not None else None
        return LoopDetectionSettings(
            enabled=True,
            warn_threshold=self.warn_threshold,
            critical_threshold=max(self.critical_threshold, self.warn_threshold + 1),
            on_warning=self.on_warning,
            on_critical=self.on_critical,
            reflection=reflection,
            thread_chars_threshold=self.thread_chars_threshold,
            detector_thresholds=overrides,
            **flags,
        )


def _merge_nested_mapping(
    project: dict[str, Any] | None,
    agent: dict[str, Any] | None,
    key: str,
) -> dict[str, Any] | None:
    project_val = (project or {}).get(key)
    agent_val = (agent or {}).get(key)
    if isinstance(project_val, dict) and isinstance(agent_val, dict):
        return project_val | agent_val
    if isinstance(agent_val, dict):
        return dict(agent_val)
    if isinstance(project_val, dict):
        return dict(project_val)
    return None


def _merge_detector_maps(
    project_detectors: dict[str, Any] | None,
    agent_detectors: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deep-merge ``detectors`` so agent frontmatter can override one entry without dropping project defaults."""
    merged: dict[str, Any] = dict(project_detectors or {})
    for name, agent_value in (agent_detectors or {}).items():
        project_value = merged.get(name)
        if isinstance(project_value, dict) and isinstance(agent_value, dict):
            merged[name] = project_value | agent_value
        else:
            merged[name] = agent_value
    return merged


#: Detectors enabled unless explicitly turned off. ``same_tool_repeat_any_args`` is
#: opt-in (see its docstring on :class:`LoopDetectionSettings`): it turns on only when named
#: (``true``, or a mapping — e.g. just its thresholds).
_DETECTOR_DEFAULT_ENABLED: dict[str, bool] = {name: name != "same_tool_repeat_any_args" for name in _DETECTOR_NAMES}


def resolve_loop_detection_settings(
    *,
    project_loop_detection: dict[str, Any] | None,
    agent_loop_detection: dict[str, Any] | None,
) -> LoopDetectionSettings | None:
    """Merge project + agent loop_detection config.

    Returns ``None`` when loop detection is disabled at all levels.

    Precedence (agent wins over project for overlapping keys):

    1. Merge project dict then agent dict (agent values override project values).
    2. If ``enabled: false`` anywhere in the merged result → return ``None``.
    3. If neither level sets ``enabled: true`` (both absent/null) → return ``None``
       (opt-in feature; must be explicitly enabled).
    """
    merged: dict[str, Any] = {}
    if project_loop_detection:
        merged.update(project_loop_detection)
    if agent_loop_detection:
        merged.update(agent_loop_detection)

    if not merged:
        return None

    enabled = TypeAdapter(bool | None).validate_python(merged.pop("enabled", None))
    if not enabled:
        return None
    for key in ("detectors", "reflection", "synthesis_model"):
        project_val = (project_loop_detection or {}).get(key)
        agent_val = (agent_loop_detection or {}).get(key)
        if key == "detectors":
            value: Any = _merge_detector_maps(
                project_val if isinstance(project_val, dict) else None,
                agent_val if isinstance(agent_val, dict) else None,
            )
        else:
            value = _merge_nested_mapping(project_loop_detection, agent_loop_detection, key)
        if value:
            merged[key] = value
    return LoopDetectionConfig.model_validate(merged).to_settings()
