"""Write benchmark cases as JSONL dataset rows (``id``, ``input``, ``expected``, ``metadata``).

The row shape Braintrust datasets accept (``bt datasets create <name> --file cases.jsonl``) and close
to what other eval tools import, so the same cases can be used outside abt.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import orjson

from abt.bench.models import Benchmark


def dataset_rows(bench: Benchmark) -> list[dict[str, Any]]:
    rows = []
    for case in bench.cases:
        checks = {name: c.model_dump(exclude_defaults=True) for name, c in case.agents.items()}
        rows.append(
            {
                "id": f"{bench.name}/{case.name}",
                "input": {"prompt": case.prompt, "sources": case.sources, "vars": case.vars},
                "expected": {"agents": checks},
                "metadata": {"benchmark": bench.name, "workflow": bench.workflow, "case": case.name},
            }
        )
    return rows


def write_dataset(benchmarks: list[Benchmark], path: Path) -> int:
    """Write every case of *benchmarks* to *path*, one JSON object per line; return the row count."""
    rows = [row for bench in benchmarks for row in dataset_rows(bench)]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(orjson.dumps(row) + b"\n" for row in rows))
    return len(rows)


__all__ = ["dataset_rows", "write_dataset"]
