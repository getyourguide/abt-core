"""``abt.model_providers`` example: a zero-cost, no-network chat model.

Use ``model_id: fake_echo:anything`` in ``profiles.yaml`` to run agents in CI
or local development without hitting a real LLM API — the model just echoes
the last human message back, deterministically.
"""

from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class EchoChatModel(BaseChatModel):
    """Deterministic stand-in chat model: no API call, no cost, no network."""

    @property
    def _llm_type(self) -> str:
        return "abt-plugin-examples-fake-echo"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        last_human = next((m.content for m in reversed(messages) if m.type == "human"), "")
        message = AIMessage(content=f"echo: {last_human}")
        return ChatResult(generations=[ChatGeneration(message=message)])


def fake_echo_provider(
    profile: Any,
    *,
    model_id: str,
    extra_model_kwargs: dict[str, Any] | None = None,
) -> BaseChatModel:
    return EchoChatModel()


__all__ = ["EchoChatModel", "fake_echo_provider"]
