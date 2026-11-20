"""Shared constants for LLM middleware warning markers.

Extracted here so modules that only need the constant keys (stream_adapter,
loop_detection_handlers) don't transitively import langchain.agents.middleware.
"""

ABT_RUN_WARNING_KEY = "abt_run_warning"
#: ``additional_kwargs`` key on a guard's closing message carrying ``{"detector", "reason"}``; read back
#: into ``RunResult.stop``. Only ``abt.infra.llm.run_stop`` writes it (a test enforces that).
ABT_RUN_STOP_KEY = "abt_run_stop"
ABT_RUN_WARNING_BUDGET = "budget_exhausted"
ABT_RUN_WARNING_LOOP = "loop_detected"
ABT_RUN_WARNING_TIMEOUT = "timeout"
#: The model stopped at its ``max_tokens`` output budget, so the answer text may end mid-sentence.
ABT_RUN_WARNING_OUTPUT_TRUNCATED = "output_truncated"

#: Tool a supervisor calls to delegate to a ``mode: async`` subagent. Shared by the background-subagent
#: middleware (registers it) and ``stream_adapter`` (credits the delegate in the run footnote).
START_SUBAGENT_TASK_TOOL = "start_subagent_task"

#: Literal span of LangGraph's ``INVALID_TOOL_NAME_ERROR_TEMPLATE`` (``langgraph.prebuilt.tool_node``).
#: Shared by ``tool_name_repair`` and ``stream_adapter`` so both match the same upstream template.
INVALID_TOOL_NAME_MARKER = "is not a valid tool, try one of ["
