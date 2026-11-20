"""Run output sinks (CLI streaming, files) and the shared span-progress primitive."""

from abt.output.progress import (
    SpanProgressView,
    create_span_progress_view,
    stderr_tty_for_rich_progress,
)
from abt.output.sink import (
    ConsoleOutputSink,
    FileOutputSink,
    NullRunOutputSink,
    RichProgressSink,
    RunOutputSink,
    TeeOutputSink,
    create_default_run_output_sink,
)

__all__ = [
    "ConsoleOutputSink",
    "FileOutputSink",
    "NullRunOutputSink",
    "RichProgressSink",
    "RunOutputSink",
    "SpanProgressView",
    "TeeOutputSink",
    "create_default_run_output_sink",
    "create_span_progress_view",
    "stderr_tty_for_rich_progress",
]
