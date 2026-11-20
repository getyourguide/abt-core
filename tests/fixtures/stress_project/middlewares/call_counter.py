"""Project-local middleware that counts model calls (smoke test)."""

from __future__ import annotations

from langchain.agents.middleware import AgentMiddleware

from abt.middleware import middleware


@middleware("call_counter")
class CallCounterMiddleware(AgentMiddleware):
    """Counts model calls and logs them."""

    def __init__(self, config: dict, ctx):
        self.max_calls = config.get("max_calls", 100)
        self._count = 0

    async def abefore_model(self, state, runtime):
        self._count += 1
        return None
