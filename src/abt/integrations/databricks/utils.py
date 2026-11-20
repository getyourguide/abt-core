"""URL/ID parsing and page URL builders for Databricks resources."""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, TypeVar
from urllib.parse import parse_qs, urlparse

T = TypeVar("T")


def _segment_after(text: str, marker: str) -> str | None:
    """Return the path segment immediately following *marker*, or None."""
    lower = text.lower()
    idx = lower.find(marker.lower())
    if idx < 0:
        return None
    rest = text[idx + len(marker) :]
    end = len(rest)
    for sep in "/?#":
        pos = rest.find(sep)
        if pos >= 0:
            end = min(end, pos)
    segment = rest[:end]
    return segment if segment else None


_HEX_DASH_CHARS = frozenset("0123456789abcdefABCDEF-")


def _is_hex_dash_id(value: str) -> bool:
    """Return True if value looks like a Databricks hex-dash ID (e.g. uuid or hex hash)."""
    return bool(value) and all(c in _HEX_DASH_CHARS for c in value)


def _query_param(text: str, key: str) -> str | None:
    """Extract a query-string parameter value by *key* (case-insensitive), validated as hex-dash ID."""
    parsed = urlparse(text)

    def _find_in_qs(raw_qs: str) -> str | None:
        qs = parse_qs(raw_qs, keep_blank_values=False)
        lower_key = key.lower()
        for k, vals in qs.items():
            if k.lower() == lower_key and vals and _is_hex_dash_id(vals[0]):
                return vals[0]
        return None

    found = _find_in_qs(parsed.query)
    if found:
        return found
    fragment_qs = parsed.fragment.split("?", 1)
    if len(fragment_qs) == 2:
        found = _find_in_qs(fragment_qs[1])
        if found:
            return found
    return None


def _digits_after(text: str, marker: str) -> str | None:
    """Return consecutive ASCII decimal digits immediately following *marker*."""
    lower = text.lower()
    idx = lower.find(marker.lower())
    if idx < 0:
        return None
    rest = text[idx + len(marker) :]
    digits = []
    for c in rest:
        if c in "0123456789":
            digits.append(c)
        else:
            break
    return "".join(digits) if digits else None


def extract_cluster_id(url_or_id: str) -> str:
    """Extract cluster ID from a URL or return the bare ID."""
    text = url_or_id.strip()
    found = _segment_after(text, "/clusters/")
    return found if found else text


def _require_int_string(text: str, *, field_name: str, noun: str) -> str:
    """Validate *text* converts cleanly with ``int()``, returning it unchanged.

    ``str.isdigit()`` is not a reliable proxy for "``int()`` will accept
    this" -- e.g. superscript digits like ``"²"`` return ``True`` from
    ``isdigit()`` but still raise ``ValueError`` from ``int()``. Attempting
    the real conversion here is the only way to guarantee callers don't hit
    a raw, confusing ``int()`` failure further downstream.
    """
    try:
        int(text)
    except ValueError:
        raise ValueError(
            f"{field_name} must be a numeric {noun} ID or a Databricks {noun} URL, got {text!r}."
        ) from None
    return text


def extract_job_id(url_or_id: str) -> str:
    """Extract job ID from a URL or return the bare ID.

    Raises ``ValueError`` if the result isn't numeric, so callers get a clear
    error instead of a raw ``int()`` failure once they convert it downstream.
    """
    text = url_or_id.strip()
    for marker in ("#job/", "/jobs/"):
        found = _digits_after(text, marker)
        if found:
            return found
    return _require_int_string(text, field_name="job_id_or_url", noun="job")


def extract_run_id(url_or_id: str) -> str:
    """Extract run ID from a URL or return the bare ID.

    Raises ``ValueError`` if the result isn't numeric, so callers get a clear
    error instead of a raw ``int()`` failure once they convert it downstream.
    """
    text = url_or_id.strip()
    for marker in ("/run/", "/runs/"):
        found = _digits_after(text, marker)
        if found:
            return found
    return _require_int_string(text, field_name="run_id_or_url", noun="run")


def extract_warehouse_id(url_or_id: str) -> str:
    """Extract SQL warehouse ID from a URL or return the bare ID."""
    text = url_or_id.strip()
    found = _segment_after(text, "/sql/warehouses/")
    if found and _is_hex_dash_id(found):
        return found
    return text


def extract_query_id(url_or_id: str) -> str:
    """Extract saved query ID from a URL or return the bare ID."""
    text = url_or_id.strip()
    found = _segment_after(text, "/sql/queries/")
    if found and _is_hex_dash_id(found):
        return found
    return text


def extract_query_history_id(url_or_id: str) -> str:
    """Extract SQL query-history ID from a history URL (?queryId=) or bare ID."""
    text = url_or_id.strip()
    found = _query_param(text, "queryId")
    return found if found else text


def extract_endpoint_id(url_or_id: str) -> str:
    """Extract SQL warehouse endpoint ID from a history URL (?endpointId=) or bare ID."""
    text = url_or_id.strip()
    found = _query_param(text, "endpointId")
    if found:
        return found
    found = _segment_after(text, "/sql/warehouses/")
    if found and _is_hex_dash_id(found):
        return found
    return text


def extract_notebook_object_id(url_or_id: str) -> str:
    """Extract notebook object ID from an editor URL or bare numeric ID."""
    text = url_or_id.strip()
    found = _digits_after(text, "/editor/notebooks/")
    if found:
        return found
    return text


def extract_command_id(url_or_id: str) -> str | None:
    """Extract command/cell ID from an editor URL fragment (#command/123)."""
    return _digits_after(url_or_id.strip(), "#command/")


def is_editor_notebook_url(url_or_id: str) -> bool:
    """True when input looks like a Databricks notebook editor URL or object ID."""
    text = url_or_id.strip()
    return _digits_after(text, "/editor/notebooks/") is not None or text.isdigit()


def build_job_page_url(host: str, job_id: int | str) -> str:
    return f"{host.rstrip('/')}/#job/{job_id}"


def build_run_page_url(host: str, job_id: int | str, run_id: int | str) -> str:
    return f"{host.rstrip('/')}/#job/{job_id}/run/{run_id}"


def clamp_limit(limit: int, *, default: int, maximum: int) -> int:
    """Return a positive limit capped at *maximum*; non-positive values use *default*."""
    if limit <= 0:
        return default
    return min(limit, maximum)


def truncate_sql(text: str, *, max_chars: int = 500) -> str:
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped
    return stripped[: max_chars - 3] + "..."


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    """Notebook tracebacks arrive colour-coded; the escapes cost tokens and carry no information."""
    return _ANSI.sub("", text)


def truncate_text(text: str, *, max_chars: int = 12_000) -> str:
    """Truncate long stdout/log blobs for markdown output, saying how much was cut."""
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped
    return f"{stripped[:max_chars]}\n[... {len(stripped) - max_chars} more characters cut]"


def format_epoch_ms(value: object) -> str | None:
    """ISO-8601 UTC for a Databricks epoch-millisecond field; models misread raw milliseconds."""
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def truncate_ends(text: str, *, max_chars: int, head_chars: int) -> str:
    """Keep the start and the end of a long blob and say how much of the middle was cut.

    Tracebacks end with the exception and logs end with the failure, so keeping only the head would
    drop exactly what the reader needs; the head still identifies where the output came from.
    """
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped
    tail_chars = max_chars - head_chars
    cut = len(stripped) - max_chars
    return f"{stripped[:head_chars]}\n[... {cut} characters cut from the middle]\n{stripped[-tail_chars:]}"


def iso_to_epoch_ms(value: str, *, name: str) -> int | None:
    """Epoch milliseconds for an ISO-8601 timestamp or date; ``None`` when empty, UTC when no zone is given."""
    text = value.strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"{name} must be an ISO-8601 timestamp such as 2026-11-01T00:00:00Z or 2026-11-01, got {value!r}."
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000)


def take_page(items: Iterable[T], cap: int) -> tuple[list[T], bool]:
    """First *cap* items plus whether more exist; reads one extra item so the answer is not a guess.

    Takes any iterable so SDK iterators stop paging as soon as the cap is reached instead of
    walking every page.
    """
    taken = list(itertools.islice(items, cap + 1))
    return taken[:cap], len(taken) > cap


def more_results_line(shown: int, *, narrow_with: str | None = None) -> str:
    """Closing line for a list that hit its cap, so the model knows the answer is partial."""
    narrow = f"Narrow with {narrow_with}, or raise" if narrow_with else "Raise"
    return f"\n_Showing the first {shown}; more exist. {narrow} limit._"


def enum_value(value: object | None) -> str | None:
    if value is None:
        return None
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)


def run_failure_fields(obj: Any) -> dict[str, str | None]:
    """Why a run or task ended: the termination message and code, from ``status`` or the older ``state``.

    ``state.state_message`` is the only place older SDK objects carry the reason; newer runs put it in
    ``status.termination_details``. Both are unstructured text, so only the code is safe to branch on.
    """
    details = getattr(getattr(obj, "status", None), "termination_details", None)
    state = getattr(obj, "state", None)
    message = getattr(details, "message", None) or getattr(state, "state_message", None)
    return {
        "message": message if isinstance(message, str) and message.strip() else None,
        "termination_code": enum_value(getattr(details, "code", None)),
        "termination_type": enum_value(getattr(details, "type", None)),
    }


def run_lifecycle_fields(obj: Any) -> dict[str, str | None]:
    """Extract lifecycle/result fields from Run, BaseRun, or RunTask (SDK shape varies)."""
    state = getattr(obj, "state", None)
    if state is not None and type(state).__module__.startswith("databricks."):
        return {
            "life_cycle_state": enum_value(getattr(state, "life_cycle_state", None)),
            "result_state": enum_value(getattr(state, "result_state", None)),
            "state": enum_value(getattr(state, "life_cycle_state", None) or getattr(state, "result_state", None)),
        }
    status = getattr(obj, "status", None)
    if status is not None and type(status).__module__.startswith("databricks."):
        term = getattr(status, "termination_details", None)
        if term is not None:
            return {
                "life_cycle_state": enum_value(getattr(status, "state", None)),
                "result_state": enum_value(getattr(term, "type", None) or getattr(term, "code", None)),
                "state": enum_value(getattr(status, "state", None)),
            }
    return {
        "life_cycle_state": enum_value(getattr(obj, "life_cycle_state", None)),
        "result_state": enum_value(getattr(obj, "result_state", None)),
        "state": enum_value(getattr(obj, "state", None)),
    }
