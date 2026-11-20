"""Pydantic models for resolved profile targets."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# Precedence policy for model-call kwargs, expressed as data rather than scattered
# ``if`` blocks. ``tunable`` params are profile defaults the agent/project layer may
# override; ``authoritative`` params are owned by the profile and applied last so
# upstream layers cannot override them. To change a param's override policy, move its
# name between these two tuples — that is the single place the rule lives.
#
# ``max_tokens`` is tunable, not authoritative: it's a per-response output-length
# knob agents are documented to override via frontmatter ``model_kwargs`` (see
# docs/build/agents.md, docs/reference/configuration.md). ``timeout``/``max_retries``
# stay authoritative — those are reliability guardrails the profile owns.
TUNABLE_MODEL_PARAMS = ("temperature", "max_tokens")
AUTHORITATIVE_MODEL_PARAMS = ("timeout", "max_retries")


class ProviderConfig(BaseModel):
    """One named provider in the providers: section of profiles.yaml."""

    model_config = ConfigDict(extra="ignore")

    type: str
    model_id: str | None = None
    region: str = ""
    api_key: str | None = None
    base_url: str | None = None
    credentials: dict[str, dict[str, str]] = Field(default_factory=dict)


class ProfileTarget(BaseModel):
    model_config = ConfigDict(extra="ignore")

    target_name: str = Field(
        default="",
        description="Name of the ``outputs.<name>`` block this profile was resolved from (shown in the compile banner).",
    )
    model_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Default model, provider-prefixed with the LangChain ``init_chat_model`` "
            "provider name, e.g. ``bedrock_converse:eu.anthropic.claude-haiku-5-5``, "
            "``openai:gpt-4o``, ``anthropic:claude-...``. Agents may override per-model; "
            "a different prefix selects a different provider in the same workflow."
        ),
    )
    region: str = ""
    temperature: float | None = Field(
        default=None,
        description=(
            "Sampling temperature forwarded to the underlying LangChain chat model. "
            "``None`` omits the parameter so the provider uses its native default "
            "(required for models that do not accept temperature)."
        ),
    )
    max_tokens: int = 10_000
    timeout: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Per-request timeout in seconds, forwarded to the underlying LangChain chat model "
            "(e.g. ChatBedrockConverse, ChatOpenAI, ChatAnthropic). Must be > 0 when set; "
            "``None`` defers to the provider default."
        ),
    )
    max_retries: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Maximum retries the underlying LangChain chat model will perform on transient failures "
            "(throttling, 5xx). Distinct from abt's ToolRetryMiddleware which only covers tool calls. "
            "``None`` defers to the provider default."
        ),
    )
    model_kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Provider-specific keyword arguments forwarded to the LangChain chat model constructor. "
            "Merged (profile < project < agent) so each layer can override specific keys. "
            "Examples: ``{top_p: 0.9}`` for OpenAI, ``{top_k: 40}`` for Anthropic."
        ),
    )
    credentials: dict[str, dict[str, str]] = Field(default_factory=dict)
    env: dict[str, str] = Field(default_factory=dict)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)

    def get_credentials(self, namespace: str) -> dict[str, str]:
        raw = self.credentials.get(namespace, {})
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items()}

    def to_model_kwargs(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """Sole source of truth for chat-model constructor kwargs.

        Every consumer that builds a LangChain chat model must go through here so the
        precedence contract lives in one place. Merge order (last wins)::

            model_kwargs < tunable fields < extra < authoritative fields

        ``extra`` is the resolved agent/project/delegation layer (see
        ``_resolve_model_kwargs``). Params left unset (``None``) are omitted so the
        provider default holds — the one exception is ``max_tokens``, which always
        carries a concrete profile default. Policy lives in :data:`TUNABLE_MODEL_PARAMS`
        and :data:`AUTHORITATIVE_MODEL_PARAMS`, not in this function body.
        """
        kwargs: dict[str, Any] = {}
        if self.model_kwargs:
            kwargs.update(self.model_kwargs)
        for name in TUNABLE_MODEL_PARAMS:
            value = getattr(self, name)
            if value is not None:
                kwargs[name] = value
        if extra:
            kwargs.update(extra)
        for name in AUTHORITATIVE_MODEL_PARAMS:
            value = getattr(self, name)
            if value is not None:
                kwargs[name] = value
        return kwargs
