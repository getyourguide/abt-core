"""Public entry point: run one agent in a runtime-agnostic orchestration flow."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from abt.checkpoint import CheckpointSpec
from abt.contracts.confirmation import ConfirmationGate
from abt.contracts.sinks import RunOutputSink
from abt.contracts.types import RunResult
from abt.core.components.stream_processor import StreamProcessor
from abt.core.orchestrator.agent_run import run_agent_in_workspace
from abt.infra.llm.image_support import ImageAttachment
from abt.runtime import AgentConfig


async def run_agent(
    config: AgentConfig,
    prompt: str,
    *,
    thread_context: str | None = None,
    output_sink: RunOutputSink | None = None,
    deadline_check: Callable[[], bool] | None = None,
    run_results_dir: Path | None = None,
    thread_id: str | None = None,
    stream_processor: StreamProcessor | None = None,
    skip_handlers: bool = False,
    confirmation_gate: ConfirmationGate | None = None,
    checkpoint_spec: CheckpointSpec | None = None,
    source_thread_keys: list[str] | None = None,
    run_id: str | None = None,
    images: list[ImageAttachment] | None = None,
) -> RunResult:
    """Run one agent execution in a runtime-agnostic core orchestration flow.

    Pass ``stream_processor`` to override how the LangGraph loop is executed
    (subclass :class:`~abt.core.components.stream_processor.StreamProcessor`
    or supply a custom instance). Sequential upstream agents receive the same
    instance. Default ``None`` uses the library's shared processor.

    Set ``skip_handlers=True`` to suppress ``on_success`` / ``on_failure`` handler
    dispatch — used by ``abt test`` so test runs do not trigger side-effects
    (Slack notifications, CI webhooks, etc.).

    Pass ``confirmation_gate`` to supply a :class:`~abt.contracts.confirmation.ConfirmationGate`
    for human-in-the-loop tool approval. The gate is bound on
    :data:`~abt.contracts.confirmation.current_confirmation_gate` before the run
    starts and reset when the run completes.
    """
    with ExitStack() as stack:
        if run_results_dir is None:
            run_results_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="agent-factory-")))
        return await run_agent_in_workspace(
            config,
            prompt,
            thread_context=thread_context,
            output_sink=output_sink,
            deadline_check=deadline_check,
            thread_id=thread_id,
            run_results_dir=run_results_dir,
            stream_processor=stream_processor,
            skip_handlers=skip_handlers,
            confirmation_gate=confirmation_gate,
            checkpoint_spec=checkpoint_spec,
            source_thread_keys=source_thread_keys,
            run_id=run_id,
            images=images,
        )
