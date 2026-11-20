"""Doctor baselines: record today's findings so ``--fail-on`` only gates new ones."""

from __future__ import annotations

from pathlib import Path

import orjson

from abt.doctor.models import DoctorReport

_VERSION = 1

BaselineKey = tuple[str, str]


def write_baseline(report: DoctorReport, path: Path) -> int:
    """Write one ``{agent, rule}`` entry per finding in *report*; return how many were recorded.

    The key is deliberately coarse (no message): messages carry numbers and model output that change
    between runs, which would turn every baselined finding into a "new" one.
    """
    keys = sorted({f.baseline_key for f in report.findings})
    payload = {"version": _VERSION, "findings": [{"agent": agent, "rule": rule} for agent, rule in keys]}
    path.write_bytes(orjson.dumps(payload, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS) + b"\n")
    return len(keys)


def load_baseline(path: Path) -> frozenset[BaselineKey]:
    """Read a file written by :func:`write_baseline`; raise ``ValueError`` with a user-facing message."""
    try:
        data = orjson.loads(path.read_bytes())
    except FileNotFoundError:
        raise ValueError(f"Baseline file not found: {path}") from None
    except orjson.JSONDecodeError as exc:
        raise ValueError(f"Baseline file is not valid JSON: {path} ({exc})") from exc
    if not isinstance(data, dict) or data.get("version") != _VERSION:
        raise ValueError(f"Baseline file {path} is not a version {_VERSION} doctor baseline.")
    try:
        return frozenset((str(e["agent"]), str(e["rule"])) for e in data.get("findings") or [])
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Baseline file {path} has a malformed finding entry.") from exc


__all__ = ["BaselineKey", "load_baseline", "write_baseline"]
