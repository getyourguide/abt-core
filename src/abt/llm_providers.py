"""Pluggable chat model factories keyed by provider name.

Provider names match LangChain's ``init_chat_model`` providers (``bedrock_converse``,
``openai``, ``anthropic``, ``azure_openai``) and are selected by the ``provider:`` prefix
on a model id. Built-ins register via :func:`register_provider`. Third-party packages
declare the ``abt.model_providers`` setuptools entry-point group; each name is a provider
prefix, and the loaded object must be a callable
``(profile, *, model_id: str, extra_model_kwargs: dict | None) -> chat_model`` (same as built-ins).
Resolution uses :func:`~abt.contracts.registry.resolve_first_match`: built-ins win
over entry points when the same name is registered twice. A prefix with no registered
factory is delegated to LangChain ``init_chat_model``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from functools import cache, wraps
from typing import Any

from abt.contracts.registry import TwoLayerRegistry, discover_entrypoint_plugins
from abt.infra.extras import missing_provider_message, missing_provider_package
from abt.log import get_logger
from abt.profiles import ProfileTarget

logger = get_logger(__name__)

MODEL_PROVIDERS: dict[str, Callable[..., Any]] = {}

_ENTRYPOINT_GROUP = "abt.model_providers"


def _is_model_factory(obj: Any) -> bool:
    """Entry-point objects must be callables matching built-in factory signatures."""
    return callable(obj)


@cache
def _discover_entrypoint_model_providers() -> dict[str, Callable[..., Any]]:
    """Load ``abt.model_providers`` setuptools entry points (third-party types)."""
    raw = discover_entrypoint_plugins(_ENTRYPOINT_GROUP, accept=_is_model_factory)
    return {str(k).strip().lower(): v for k, v in raw.items() if str(k).strip()}


def _model_provider_primary() -> dict[str, Callable[..., Any]]:
    from abt.runtime.project_runtime import get_model_provider_map

    return get_model_provider_map()


_MODEL_RESOLVER = TwoLayerRegistry[Callable[..., Any]](
    load_primary=_model_provider_primary,
    load_secondary=_discover_entrypoint_model_providers,
    normalize_key=lambda s: str(s or "").strip().lower(),
)


def reset_model_provider_entrypoint_cache() -> None:
    """Clear cached ``abt.model_providers`` entry points (for tests)."""
    _discover_entrypoint_model_providers.cache_clear()


def register_provider(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        MODEL_PROVIDERS[name.lower()] = fn
        return fn

    return deco


def _require_provider_package(provider: str) -> None:
    """Fail with the extra to install, instead of the bare ``No module named 'langchain_*'``."""
    missing = missing_provider_package(provider)
    if missing:
        raise ImportError(missing_provider_message(provider, *missing))


def _bedrock_tool_choice_kind(tool_choice: Any) -> str | None:
    """Bedrock's name for *tool_choice* (``auto`` / ``any`` / ``tool``), parsed as langchain-aws does."""
    if isinstance(tool_choice, dict):
        return next(iter(tool_choice), None)
    return tool_choice if tool_choice in ("auto", "any") else "tool"


def _accepted_tool_choice(supported: Any, tool_choice: Any) -> Any:
    """*tool_choice* if the model accepts it, else ``auto``, else none (the provider default).

    ``supported`` is langchain-aws's ``supports_tool_choice_values``: ``None`` when it does not know
    the model (leave the request alone), ``()`` when it knows of no tool-choice support, which also
    covers models it has simply not heard of.
    """
    if not tool_choice or supported is None or _bedrock_tool_choice_kind(tool_choice) in supported:
        return tool_choice
    return "auto" if "auto" in supported else None


_TOOL_CHOICE_FALLBACK_BEDROCK_IDS: set[int] = set()


def _ensure_tool_choice_fallback(chat_bedrock_cls: Any) -> None:
    """Patches ``chat_bedrock_cls.bind_tools`` in place to degrade a tool choice the model rejects.

    LangChain's ``ToolStrategy`` binds the ``output_schema`` tool with ``tool_choice="any"``. Claude
    Sonnet 5.5 and Opus 5.5 on Bedrock reject ``any``/``tool`` (``ValidationException``), so every
    ``output_schema`` agent on them failed on its first call. langchain-aws already knows which choices
    a model takes (``supports_tool_choice_values``) but only falls back to ``auto`` when extended
    thinking is on, and raises otherwise. The model is then free to answer in prose instead of calling
    the schema tool, which :class:`~abt.infra.llm.structured_output_guard.StructuredOutputGuardMiddleware`
    recovers.

    Patched in place (rather than via a subclass) for the same reason as :func:`_ensure_role_repair`:
    ``lc_id()``, which tracing uses to name spans, keeps reading ``ChatBedrockConverse``.
    """
    if not isinstance(chat_bedrock_cls, type) or id(chat_bedrock_cls) in _TOOL_CHOICE_FALLBACK_BEDROCK_IDS:
        return
    original_bind_tools = chat_bedrock_cls.bind_tools

    @wraps(original_bind_tools)
    def bind_tools(self: Any, tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> Any:
        accepted = _accepted_tool_choice(getattr(self, "supports_tool_choice_values", None), tool_choice)
        if accepted != tool_choice:
            logger.debug("%s: tool_choice=%r not supported, using %r", self.model_id, tool_choice, accepted)
        return original_bind_tools(self, tools, tool_choice=accepted, **kwargs)

    chat_bedrock_cls.bind_tools = bind_tools
    _TOOL_CHOICE_FALLBACK_BEDROCK_IDS.add(id(chat_bedrock_cls))


@register_provider("bedrock_converse")
def _bedrock_factory(
    profile: ProfileTarget,
    *,
    model_id: str,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> Any:
    _require_provider_package("bedrock_converse")
    from langchain_aws import ChatBedrockConverse

    _ensure_tool_choice_fallback(ChatBedrockConverse)

    region = (profile.region or "").strip() or os.environ.get("AWS_REGION", "us-east-1")
    model = ChatBedrockConverse(
        model=model_id,
        region_name=region,
        **profile.to_model_kwargs(extra_model_kwargs),
    )
    supported = getattr(model, "supports_tool_choice_values", None)
    if supported is not None and "any" not in supported:
        if supported:
            logger.info(
                "%s accepts tool_choice %s only: a tool call abt asks to be forced (the output_schema tool) is "
                "requested as 'auto', so the model may answer in text; abt then asks once for the tool call.",
                model_id,
                tuple(supported),
            )
        else:
            logger.info(
                "langchain-aws lists no tool_choice support for %s (it may simply not know the model): a tool call "
                "abt asks to be forced is sent without a tool_choice. If the model takes one, set "
                "supports_tool_choice_values (e.g. [auto, any, tool]) in model_kwargs.",
                model_id,
            )
    return model


def _repaired_response(response: Any) -> Any:
    """Returns a copy of ``response`` with any falsy ``choices[].message.role`` set to
    ``"assistant"``, leaving the original object untouched -- callers besides langchain
    (tracing, error reporting) may still hold a reference to it and need the real value.
    """
    if isinstance(response, dict):
        choices = response.get("choices") or []
        if not any(isinstance(c, dict) and not (c.get("message") or {}).get("role") for c in choices):
            return response
        new_choices = [
            {**c, "message": {**c["message"], "role": "assistant"}}
            if isinstance(c, dict) and isinstance(c.get("message"), dict) and not c["message"].get("role")
            else c
            for c in choices
        ]
        return {**response, "choices": new_choices}

    choices = getattr(response, "choices", None) or []
    if not any(getattr(getattr(c, "message", None), "role", None) in (None, "") for c in choices):
        return response
    new_choices = [
        c.model_copy(update={"message": c.message.model_copy(update={"role": "assistant"})})
        if getattr(getattr(c, "message", None), "role", None) in (None, "")
        else c
        for c in choices
    ]
    return response.model_copy(update={"choices": new_choices})


_ROLE_REPAIRED_CHAT_OPENAI_IDS: set[int] = set()


def _ensure_role_repair(chat_openai_cls: Any) -> None:
    """Patches ``chat_openai_cls._create_chat_result`` in place to default a null
    ``choices[].message.role`` to ``"assistant"``.

    Works around OpenAI-compatible gateways/proxies returning ``role: null`` (langchain-ai/langchain#34328, #35059).
    Patched in place (rather than via a subclass) so ``lc_id()``/serialization identity --
    which Braintrust and other LangChain tracing integrations use to name spans -- still
    reads ``ChatOpenAI``. Guarded by ``id()`` so repeated calls (or a ``MagicMock`` fake
    module some tests substitute for ``langchain_openai``) don't re-patch or raise.
    """
    if not isinstance(chat_openai_cls, type) or id(chat_openai_cls) in _ROLE_REPAIRED_CHAT_OPENAI_IDS:
        return

    original_create_chat_result = chat_openai_cls._create_chat_result

    def _create_chat_result(self: Any, response: Any, generation_info: dict[str, Any] | None = None) -> Any:
        response = _repaired_response(response)
        return original_create_chat_result(self, response, generation_info)

    chat_openai_cls._create_chat_result = _create_chat_result
    _ROLE_REPAIRED_CHAT_OPENAI_IDS.add(id(chat_openai_cls))


@register_provider("openai")
def _openai_factory(
    profile: ProfileTarget,
    *,
    model_id: str,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> Any:
    _require_provider_package("openai")
    creds = profile.get_credentials("openai")
    api_key = (creds.get("api_key") or os.environ.get("OPENAI_API_KEY", "")).strip()
    if not api_key:
        raise ValueError(
            "Missing API key for OpenAI. Set 'api_key' under credentials.openai in profiles.yaml "
            "or the OPENAI_API_KEY environment variable."
        )
    from langchain_openai import ChatOpenAI

    _ensure_role_repair(ChatOpenAI)

    base_url = creds.get("base_url") or None
    return ChatOpenAI(
        model=model_id,
        api_key=api_key,
        base_url=base_url,
        **profile.to_model_kwargs(extra_model_kwargs),
    )


@register_provider("anthropic")
def _anthropic_factory(
    profile: ProfileTarget,
    *,
    model_id: str,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> Any:
    _require_provider_package("anthropic")
    creds = profile.get_credentials("anthropic")
    api_key = (creds.get("api_key") or os.environ.get("ANTHROPIC_API_KEY", "")).strip()
    if not api_key:
        raise ValueError(
            "Missing API key for Anthropic. Set 'api_key' under credentials.anthropic in profiles.yaml "
            "or the ANTHROPIC_API_KEY environment variable."
        )
    from langchain_anthropic import ChatAnthropic

    base_url = creds.get("base_url") or None
    return ChatAnthropic(
        model=model_id,
        api_key=api_key,
        base_url=base_url,
        **profile.to_model_kwargs(extra_model_kwargs),
    )


@register_provider("azure_openai")
def _azure_factory(
    profile: ProfileTarget,
    *,
    model_id: str,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> Any:
    _require_provider_package("azure_openai")
    creds = profile.get_credentials("azure")
    azure_endpoint = (creds.get("azure_endpoint") or os.environ.get("AZURE_OPENAI_ENDPOINT", "")).strip()
    api_key = (creds.get("api_key") or os.environ.get("AZURE_OPENAI_API_KEY", "") or "").strip()
    if not azure_endpoint:
        raise ValueError(
            "Missing Azure OpenAI endpoint. Set 'azure_endpoint' under credentials.azure in profiles.yaml "
            "or the AZURE_OPENAI_ENDPOINT environment variable."
        )
    if not api_key:
        raise ValueError(
            "Missing API key for Azure OpenAI. Set 'api_key' under credentials.azure in profiles.yaml "
            "or the AZURE_OPENAI_API_KEY environment variable."
        )
    from langchain_openai import AzureChatOpenAI

    return AzureChatOpenAI(
        azure_endpoint=azure_endpoint,
        api_key=api_key,
        api_version=creds.get("api_version") or os.environ.get("AZURE_OPENAI_API_VERSION", "2024-02-15-preview"),
        deployment_name=model_id,
        **profile.to_model_kwargs(extra_model_kwargs),
    )


def _parse_provider_prefix(model_id: str, profile: ProfileTarget) -> tuple[str | None, str, ProfileTarget]:
    """Parse a ``provider:model`` prefix. Returns (provider, actual_model_id, effective_profile).

    ``provider`` is the text before the first colon (or ``None`` when there is no
    colon at all). A ``profile.providers`` entry rewrites the effective profile (named
    sub-provider with its own region/credentials). The caller resolves ``provider``
    against the factory registry: a hit gets abt's profile-aware factory, a miss is
    delegated to LangChain ``init_chat_model``.

    This is purely syntactic — it does not decide whether ``provider`` is a *real*
    provider. A Bedrock version id (e.g. ``...sonnet-4-20250514-v1:0``) yields
    ``provider="...sonnet-4-20250514-v1"``, which won't resolve to a factory, so the
    caller delegates the original string to LangChain (which infers/rejects it).
    """
    if ":" not in model_id:
        return None, model_id, profile

    prefix, _, rest = model_id.partition(":")
    prefix_lower = prefix.strip().lower()
    rest = rest.strip()

    if prefix_lower in profile.providers:
        provider_cfg = profile.providers[prefix_lower]
        provider_type = provider_cfg.type.strip().lower()
        creds = dict(provider_cfg.credentials)
        if provider_cfg.api_key or provider_cfg.base_url:
            type_creds = dict(creds.get(provider_type, {}))
            if provider_cfg.api_key:
                type_creds["api_key"] = provider_cfg.api_key
            if provider_cfg.base_url:
                type_creds["base_url"] = provider_cfg.base_url
            creds[provider_type] = type_creds
        ephemeral = ProfileTarget(
            model_id=rest,
            region=provider_cfg.region or profile.region,
            max_tokens=profile.max_tokens,
            timeout=profile.timeout,
            max_retries=profile.max_retries,
            credentials=creds,
            providers={},
        )
        return provider_type, rest, ephemeral

    return prefix_lower, rest, profile


def model_provider(profile: ProfileTarget, *, model_id: str | None = None) -> str | None:
    """The provider :func:`create_model` would pick for *model_id*, after ``profiles.providers`` aliases."""
    selected = (model_id or profile.model_id or "").strip()
    provider, _, _ = _parse_provider_prefix(selected, profile)
    return provider


def effective_model_kwargs(
    profile: ProfileTarget,
    *,
    model_id: str | None = None,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The chat-model kwargs :func:`create_model` resolves for *model_id*, without building the model.

    A ``profiles.providers`` alias swaps in its own profile, which carries none of the target's
    ``model_kwargs``; this applies that swap, so callers that only inspect the kwargs (``abt doctor``)
    see what the model would receive.
    """
    selected = (model_id or profile.model_id or "").strip()
    _, _, effective_profile = _parse_provider_prefix(selected, profile)
    return effective_profile.to_model_kwargs(extra_model_kwargs)


def create_model(
    profile: ProfileTarget,
    *,
    model_id: str | None = None,
    subagent: bool = False,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> Any:
    default = profile.model_id
    selected = (model_id or default or "").strip()
    kind = "subagent" if subagent else "supervisor"
    if not selected:
        raise ValueError(f"Missing model id for {kind}. Set model_id in profiles.yaml.")

    # A model id with no ``provider:`` prefix at all means the abt prefix syntax was
    # omitted — give an abt-specific hint (LangChain's "specify model_provider" message
    # is API-kwarg language that doesn't map to a YAML model_id). Names come from the
    # factory registry, not a hand-maintained list.
    if ":" not in selected:
        native = sorted(_MODEL_RESOLVER.all_names())
        raise ValueError(
            f"Model id {selected!r} for {kind} has no provider prefix. Prefix it with a "
            f"provider, e.g. 'bedrock_converse:{selected}' or 'openai:{selected}'. "
            f"abt-native providers: {native}; any other LangChain init_chat_model provider "
            f"(groq, ollama, google_genai, …) is also accepted."
        )

    # Single decision point: an abt-native provider prefix gets the profile-aware
    # factory (region/credentials); a prefix LangChain knows but abt doesn't (groq,
    # ollama, …) is handed whole to init_chat_model, which owns its resolution/errors.
    t, actual_model, effective_profile = _parse_provider_prefix(selected, profile)

    # A prefix with no model after it (``bedrock_converse:``) is a config error —
    # catch it here rather than constructing a chat model with an empty model id.
    if t and not actual_model:
        raise ValueError(
            f"Missing model id for {kind}: {selected!r} has a provider prefix but no model. Use e.g. '{t}:<model>'."
        )

    factory = _MODEL_RESOLVER.resolve(t) if t else None

    if factory is None:
        from langchain.chat_models import init_chat_model

        # Hand LangChain the resolved id. A profile.providers entry rewrites an alias
        # prefix to a real provider (``myprov:`` → ``groq:``); otherwise pass the
        # original string verbatim (preserving case / version colons / ARNs) for
        # LangChain to parse, infer, or reject.
        delegated = f"{t}:{actual_model}" if effective_profile is not profile else selected
        logger.debug("Initializing model via langchain init_chat_model: %s", delegated)
        return init_chat_model(delegated, **effective_profile.to_model_kwargs(extra_model_kwargs))

    # DEBUG: this choke point also builds the compaction, grader and doctor models, so an
    # INFO line here reads as several "supervisors"; the agent's own model is logged by agent_factory.
    logger.debug("Initializing model via %s: %s", t, actual_model)
    return _call_factory(factory, effective_profile, model_id=actual_model, extra_model_kwargs=extra_model_kwargs)


def _call_factory(
    factory: Callable[..., Any],
    profile: ProfileTarget,
    *,
    model_id: str,
    extra_model_kwargs: dict[str, Any] | None,
) -> Any:
    return factory(profile, model_id=model_id, extra_model_kwargs=extra_model_kwargs)


def debug_ping(profile: ProfileTarget) -> str | None:
    """Cheap liveness probe for ``abt debug`` — the LLM equivalent of dbt's ``select 1``.

    Builds the chat model for *profile* through :func:`create_model` (so credential
    resolution, the ``provider:`` prefix and every profile kwarg go through the same
    choke point a real run uses) and issues a minimal one-token completion. Returns
    ``None`` on success or a human-readable error string on failure — the caller wraps
    that into a check status. Never raises.

    ``timeout`` is ``authoritative`` in :meth:`ProfileTarget.to_model_kwargs`, so
    ``extra_model_kwargs`` cannot lower it — we clone the profile instead (this also
    keeps ``max_tokens`` and ``timeout`` set the same way for symmetry). ``timeout``
    is capped so the probe (and thus ``abt debug``) can never hang indefinitely on an
    unreachable endpoint.
    """
    from langchain_core.messages import HumanMessage

    probe = profile.model_copy(update={"max_tokens": 1, "timeout": profile.timeout or 30})
    try:
        model = create_model(probe)
        model.invoke([HumanMessage(content="ping")])
    except Exception as exc:
        return str(exc).strip() or exc.__class__.__name__
    return None
