"""``abt watch`` — unified command group for event-driven workflow triggering.

Subcommands: ``run`` (combined single-process trigger+execute), ``produce``
(distributed: trigger → queue), ``consume`` (distributed: queue → execute),
``list`` (introspect declared triggers, no execution), ``dlq`` (inspect and replay dead-lettered jobs).
"""

from __future__ import annotations

import rich_click as click

from abt.cli.watch.consume import consume_command
from abt.cli.watch.dlq import dlq_group
from abt.cli.watch.list import list_command
from abt.cli.watch.produce import produce_command
from abt.cli.watch.run import run_command

watch_group = click.Group(
    "watch",
    help="Event-driven workflow triggering: run, produce, consume, list, dlq.",
)
watch_group.add_command(run_command)
watch_group.add_command(produce_command)
watch_group.add_command(consume_command)
watch_group.add_command(list_command)
watch_group.add_command(dlq_group)
