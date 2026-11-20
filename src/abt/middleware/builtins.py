"""Register all built-in middleware into the registry."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from pydantic import Field, PositiveInt, RootModel

from abt.infra._middleware_bridge import MiddlewareSettings, OptionalText, bare_tool_names
from abt.infra.code_interpreter import CodeInterpreterSettings
from abt.infra.collapse import CollapseSettings
from abt.infra.compaction import CompactionSettings
from abt.infra.llm.loop_detection.config import LoopDetectionConfig
from abt.infra.rubric import RubricSettings
from abt.log import get_logger
from abt.middleware.decorator import middleware
from abt.middleware.registry import FactoryContext

logger = get_logger(__name__)


def _inherited_model_kwargs(ctx: FactoryContext, model_id: str | None) -> dict[str, Any] | None:
    """The agent's ``model_kwargs`` for a helper model, or ``None`` when it is a different model.

    ``model_kwargs`` (``reasoning_effort``, ``temperature``, ``top_p``, ...) tune the agent's own
    model. They are only meaningful for a helper that resolves to that same model, so an
    executor's effort neither throttles a stronger grader nor reaches a cheaper summarizer.

    ``None`` on either side means the profile default, so it is compared as that model.
    """
    same_model = (model_id or ctx.default_model_id) == (ctx.model_id or ctx.default_model_id)
    return ctx.model_kwargs if same_model else None


class RetrySettings(MiddlewareSettings):
    """``tool_retry`` / ``model_retry`` config."""

    max_retries: int = Field(2, ge=0)
    backoff_factor: float = Field(2.0, ge=0)
    initial_delay: float = Field(1.0, ge=0)
    on_failure: Literal["continue", "error"] = "continue"


class ModelRetrySettings(RetrySettings):
    max_delay: float = Field(60.0, ge=0)


class EmptySettings(MiddlewareSettings):
    """A middleware that takes no config."""


class ProgressTrackerConfig(MiddlewareSettings):
    warmup_calls: int = Field(10, ge=1)
    check_interval: int = Field(5, ge=1)
    min_progress_rate: float = Field(0.3, ge=0, le=1)


class ModelCallLimitSettings(MiddlewareSettings):
    max_model_calls: PositiveInt | None = None
    grace_turn: bool = False


class ModelRateLimitSettings(MiddlewareSettings):
    requests_per_minute: PositiveInt
    #: Calls sharing a scope share one limit. Unset → the agent's model id, so each model has its own.
    scope: OptionalText = None
    #: A call that cannot get a slot in this long is sent anyway and left to the provider's own backoff.
    max_wait_seconds: float = Field(120.0, gt=0)
    #: Env var holding the Redis URL. The default is the queue URL `abt watch consume` reads.
    redis_url_env: str = "ABT_WATCH_QUEUE"


class ToolCallLimitSettings(RootModel[dict[str, PositiveInt]]):
    """``tool_call_limit: {tool_name: max_calls, ...}`` — flat, no wrapper key."""


class TokenBudgetSettings(MiddlewareSettings):
    max_total_tokens: PositiveInt | None = None
    #: ``run``: each turn on a checkpointed thread gets the full budget. ``thread``: one cap for the conversation.
    #: Unset → ``ABT_TOKEN_BUDGET_SCOPE``, then ``run``.
    scope: Literal["run", "thread"] | None = None


class RunTimeoutSettingsConfig(MiddlewareSettings):
    graceful_timeout_seconds: float | None = Field(None, gt=0)
    hard_timeout_seconds: float | None = Field(None, gt=0)


@middleware("tool_retry", config_model=RetrySettings)
def _tool_retry_factory(config: RetrySettings, ctx: FactoryContext) -> list[Any]:
    from langgraph.errors import GraphRecursionError

    from abt.infra.llm.tool_error_unwrap import format_tool_error
    from abt.infra.llm.tool_retry import IdempotentToolRetryMiddleware

    def _is_retryable(exc: Exception) -> bool:
        return not isinstance(exc, (RecursionError, GraphRecursionError))

    # The final-failure message goes through abt's formatter (ExceptionGroup unwrap, HTTP
    # classification, `Details:` redaction) — the same one ToolErrorMiddleware applies — instead of
    # ToolRetryMiddleware's default, which replays the raw exception text. `error` re-raises into
    # ToolErrorMiddleware, which formats it the same way.
    on_failure = "error" if config.on_failure == "error" else format_tool_error
    return [
        IdempotentToolRetryMiddleware(
            **config.model_dump(exclude={"on_failure"}), on_failure=on_failure, retry_on=_is_retryable
        )
    ]


@middleware("todo_list", config_model=EmptySettings)
def _todo_list_factory(config: EmptySettings, ctx: FactoryContext) -> list[Any]:
    """Restore the `write_todos` tool / `todos` state / planning prompt.

    deepagents>=0.7 does not wire `TodoListMiddleware` into `create_deep_agent`
    by default, so agents that want it must opt in explicitly
    via `middleware: [{todo_list: {}}]` in their frontmatter.
    """
    from langchain.agents.middleware import TodoListMiddleware

    return [TodoListMiddleware()]


@middleware(
    "steering",
    must_precede=["collapse", "compaction", "model_call_limit", "token_budget", "loop_detection", "rubric"],
    config_model=EmptySettings,
)
def _steering_factory(config: EmptySettings, ctx: FactoryContext) -> list[Any]:
    """Deliver messages sent to the conversation while the agent runs, at its next model call."""
    from abt.infra.llm.steering_middleware import SteeringMiddleware

    return [SteeringMiddleware()]


@middleware("model_retry", config_model=ModelRetrySettings)
def _model_retry_factory(config: ModelRetrySettings, ctx: FactoryContext) -> list[Any]:
    from langchain.agents.middleware import ModelRetryMiddleware

    return [ModelRetryMiddleware(**config.model_dump())]


@middleware(
    "collapse",
    must_precede=["compaction", "loop_detection", "token_budget", "rubric"],
    config_model=CollapseSettings,
)
def _collapse_factory(config: CollapseSettings, ctx: FactoryContext) -> list[Any]:
    from abt.infra.collapse import build_collapse_middleware

    return build_collapse_middleware(config, tool_names=ctx.tool_names)


@middleware(
    "compaction",
    must_precede=["loop_detection", "token_budget", "rubric"],
    config_model=CompactionSettings,
)
def _compaction_factory(settings: CompactionSettings, ctx: FactoryContext) -> list[Any]:
    from abt.infra.compaction import build_compaction_middleware

    if not ctx.get_model or ctx.run_results_dir is None:
        logger.warning("compaction is declared but this context has no model or run results dir; it is disabled")
        return []
    # ctx.model_id is None whenever the agent has no explicit `model:` override
    # and inherits the profile's default model (the common case) -- get_model(None, ...)
    # already resolves that default itself (same path the executor model uses), so
    # None must be passed through rather than treated as "no model available".
    model_id = settings.model_id or ctx.model_id
    model = ctx.get_model(model_id, extra_model_kwargs=_inherited_model_kwargs(ctx, model_id))
    # The safety clamp on `trigger` must check the agent's own context window,
    # not the (possibly different, e.g. cheaper) summarization model's -- only
    # resolve it separately when `model_id` actually overrides the agent model.
    agent_model = model if not settings.model_id else ctx.get_model(ctx.model_id, extra_model_kwargs=ctx.model_kwargs)

    # Same backend the agent itself reads through: per-run context snapshot and the
    # agent's skill discovery allowlist, not the shared <workspace>/target/context.
    from abt.runtime.agent_backend import build_agent_backend

    backend = build_agent_backend(
        ctx.run_results_dir,
        extra_routes=ctx.workspace_routes,
        context_root=ctx.context_root,
        skill_allowmap=ctx.skill_allowmap,
    )
    return build_compaction_middleware(settings, model=model, backend=backend, agent_model=agent_model)


def _synthesis_model_factory(ctx: FactoryContext, settings: Any | None) -> Callable[[], Any] | None:
    """A zero-arg factory for the synthesis model described by *settings*, or ``None`` when there is none."""
    if settings is None or not ctx.get_model:
        return None
    model_id = settings.model
    extra: dict[str, Any] | None = {"temperature": settings.temperature} if settings.temperature is not None else None
    return lambda: ctx.get_model(model_id, extra_model_kwargs=extra)


@middleware("progress_tracker", config_model=ProgressTrackerConfig)
def _progress_tracker_factory(config: ProgressTrackerConfig, ctx: FactoryContext) -> list[Any]:
    from abt.infra.llm.progress_tracker import ProgressTrackerMiddleware, ProgressTrackerSettings
    from abt.infra.llm.synthesis import parse_synthesis_settings

    synthesis_settings = parse_synthesis_settings(ctx.synthesis_model)
    return [
        ProgressTrackerMiddleware(
            ProgressTrackerSettings(enabled=True, **config.model_dump()),
            synthesis_model_factory=_synthesis_model_factory(ctx, synthesis_settings),
            synthesis_settings=synthesis_settings,
            output_schema=ctx.output_schema,
        )
    ]


@middleware("code_interpreter", config_model=CodeInterpreterSettings)
def _code_interpreter_factory(settings: CodeInterpreterSettings, ctx: FactoryContext) -> list[Any]:
    from abt.infra.code_interpreter import build_code_interpreter_middleware

    return build_code_interpreter_middleware(
        settings,
        tool_names=ctx.tool_names,
        limited_tool_names=ctx.limited_tool_names,
        gated_tool_names=ctx.gated_tool_names,
    )


@middleware(
    "model_call_limit",
    must_precede=["loop_detection"],
    config_model=ModelCallLimitSettings,
)
def _model_call_limit_factory(config: ModelCallLimitSettings, ctx: FactoryContext) -> list[Any]:
    from abt.infra.llm.synthesis import parse_synthesis_settings
    from abt.infra.llm.token_budget_middleware import AbtModelCallLimitMiddleware

    if config.max_model_calls is None:
        return []
    synthesis_settings = parse_synthesis_settings(ctx.synthesis_model)
    return [
        AbtModelCallLimitMiddleware(
            run_limit=config.max_model_calls,
            exit_behavior="end",
            grace_turn=config.grace_turn,
            output_schema_tool_name=ctx.output_schema.__name__ if ctx.output_schema else None,
            synthesis_model_factory=_synthesis_model_factory(ctx, synthesis_settings),
            synthesis_settings=synthesis_settings,
            output_schema=ctx.output_schema,
        )
    ]


@middleware("model_rate_limit", must_follow=["model_retry"], config_model=ModelRateLimitSettings)
def _model_rate_limit_factory(config: ModelRateLimitSettings, ctx: FactoryContext) -> list[Any]:
    import os

    redis_url = os.environ.get(config.redis_url_env, "").strip()
    if not redis_url:
        # The same agent files run locally without a fleet, so a missing URL is a no-op rather than an error.
        logger.warning("model_rate_limit: %s is not set, model calls go unlimited", config.redis_url_env)
        return []
    try:
        import redis  # noqa: F401
    except ImportError:
        logger.warning("model_rate_limit needs the 'queue' extra (redis); model calls go unlimited")
        return []

    from abt.infra.llm.model_rate_limit import ModelRateLimitMiddleware

    return [
        ModelRateLimitMiddleware(
            redis_url=redis_url,
            scope=config.scope or ctx.model_id or ctx.default_model_id or "default",
            requests_per_minute=config.requests_per_minute,
            max_wait_seconds=config.max_wait_seconds,
        )
    ]


@middleware("tool_call_limit", config_model=ToolCallLimitSettings)
def _tool_call_limit_factory(config: ToolCallLimitSettings, ctx: FactoryContext) -> list[Any]:
    """``tool_call_limit: {tool_name: max_calls, ...}`` — flat, no wrapper key."""
    from abt.infra.llm.tool_call_limit import ToolCallLimitMiddleware

    if not config.root:
        return []
    limits = dict(config.root)
    if ctx.tool_names:
        limits = {}
        for spec, max_calls in config.root.items():
            [name] = bare_tool_names([spec], label="tool_call_limit", bound=ctx.tool_names) or [spec]
            limits[name] = min(max_calls, limits.get(name, max_calls))
    return [ToolCallLimitMiddleware(limits)]


@middleware(
    "token_budget",
    must_precede=["loop_detection"],
    config_model=TokenBudgetSettings,
)
def _token_budget_factory(config: TokenBudgetSettings, ctx: FactoryContext) -> list[Any]:
    from abt.infra.config.settings import get_settings
    from abt.infra.llm.synthesis import parse_synthesis_settings
    from abt.infra.llm.token_budget_middleware import TokenBudgetMiddleware

    max_total_tokens = config.max_total_tokens
    if max_total_tokens is None:
        return []
    scope = config.scope or get_settings().token_budget_scope or "run"

    synthesis_settings = parse_synthesis_settings(ctx.synthesis_model)
    return [
        TokenBudgetMiddleware(
            max_total_tokens=max_total_tokens,
            synthesis_model_factory=_synthesis_model_factory(ctx, synthesis_settings),
            synthesis_settings=synthesis_settings,
            output_schema=ctx.output_schema,
            scope=scope,
            include_subagent_credits=not ctx.subagent,
        )
    ]


@middleware(
    "loop_detection",
    must_follow=["collapse", "compaction", "model_call_limit", "token_budget"],
    config_model=LoopDetectionConfig,
)
def _loop_detection_factory(config: LoopDetectionConfig, ctx: FactoryContext) -> list[Any]:
    from abt.infra.llm.loop_detection import build_loop_detection_middleware
    from abt.infra.llm.synthesis import parse_synthesis_settings

    settings = config.to_settings()

    reflection_model_factory = None
    needs_reflect = (
        settings.on_critical == "reflect"
        or settings.on_warning == "reflect"
        or any(
            override.on_critical == "reflect" or override.on_warning == "reflect"
            for override in settings.detector_thresholds.values()
        )
    )
    if needs_reflect and ctx.get_model:
        reflection_cfg = settings.reflection
        model_id = (reflection_cfg.model if reflection_cfg else None) or ctx.model_id
        reflection_temp = reflection_cfg.temperature if reflection_cfg else None
        reflection_kwargs: dict[str, Any] | None = (
            {"temperature": reflection_temp} if reflection_temp is not None else None
        )

        def _refl_factory(model_id=model_id, extra_model_kwargs=reflection_kwargs) -> Any:
            return ctx.get_model(model_id, extra_model_kwargs=extra_model_kwargs)

        reflection_model_factory = _refl_factory

    global_synthesis = parse_synthesis_settings(ctx.synthesis_model)
    ld_synthesis = parse_synthesis_settings(config.synthesis_model) or global_synthesis
    return build_loop_detection_middleware(
        settings,
        reflection_model_factory=reflection_model_factory,
        synthesis_model_factory=_synthesis_model_factory(ctx, ld_synthesis),
        synthesis_settings=ld_synthesis,
        output_schema_tool_name=ctx.output_schema.__name__ if ctx.output_schema else None,
        output_schema=ctx.output_schema,
    )


@middleware("run_timeout", config_model=RunTimeoutSettingsConfig)
def _run_timeout_factory(config: RunTimeoutSettingsConfig, ctx: FactoryContext) -> list[Any]:
    from abt.infra.llm.run_timeout_middleware import build_run_timeout_middleware, resolve_run_timeout_settings
    from abt.infra.llm.synthesis import parse_synthesis_settings

    graceful = config.graceful_timeout_seconds
    if graceful is None:
        return []

    global_synthesis = parse_synthesis_settings(ctx.synthesis_model)
    settings = resolve_run_timeout_settings(
        graceful_timeout_seconds=graceful,
        synthesis=global_synthesis,
    )
    if settings is None:
        return []

    return build_run_timeout_middleware(
        settings,
        synthesis_model_factory=_synthesis_model_factory(ctx, global_synthesis),
        output_schema=ctx.output_schema,
    )


@middleware(
    "rubric",
    must_follow=["collapse", "compaction", "loop_detection", "token_budget"],
    config_model=RubricSettings,
)
def _rubric_factory(settings: RubricSettings, ctx: FactoryContext) -> list[Any]:
    from abt.infra.rubric import build_rubric_middleware

    model_id = settings.grader_model_id or ctx.model_id
    if not model_id:
        logger.warning(
            "Rubric middleware is configured but no model could be resolved "
            "(agent has no default model and no `grader_model_id` was set). "
            "Set `grader_model_id` explicitly to enable it."
        )
        return []
    if not ctx.get_model:
        logger.warning(
            "Rubric middleware is configured but no model factory is available on this "
            "FactoryContext, so the grader model cannot be built."
        )
        return []
    model = ctx.get_model(model_id, extra_model_kwargs=_inherited_model_kwargs(ctx, model_id))
    return build_rubric_middleware(settings, model=model)
