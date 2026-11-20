"""Shared helpers for the gh tools: running ``gh`` as JSON, rendering it compactly, bounding output."""

from __future__ import annotations

import json
import re
from typing import Any

from abt.packages.tool_exec import RESPONSE_BYTES, run_in_repo
from abt.packages.tool_output import resolve_output_limit

_ERROR_PREFIXES = ("[ERROR]", "[INVALID", "[TIMEOUT]")
# ``gh pr checks`` exits 1 when a check failed and 8 while checks are pending; the table is still the answer.
_DATA_EXIT = re.compile(r"^\[ERROR\] Command failed \(exit (?:1|8)\):\n")


def failed(text: str) -> bool:
    return text.startswith(_ERROR_PREFIXES)


def out_of_range(name: str, value: int, low: int, high: int) -> str | None:
    """Reject instead of clamping: a silently reduced limit looks like the complete answer."""
    if low <= value <= high:
        return None
    return f"[ERROR] {name} must be between {low} and {high}, got {value}."


def output_limit() -> int:
    """The response size: 75 KB unless the operator set ``ABT_TOOL_MAX_OUTPUT_BYTES``."""
    return resolve_output_limit(default=RESPONSE_BYTES)


def size(text: str) -> int:
    """UTF-8 size: the limit is in bytes, and titles or logs may not be ASCII."""
    return len(text.encode("utf-8"))


def head(text: str, limit: int) -> str:
    """The first *limit* bytes of *text*, cut on a character boundary."""
    return text.encode("utf-8")[: max(limit, 0)].decode("utf-8", errors="ignore")


def tail(text: str, limit: int) -> str:
    """The last *limit* bytes of *text*, cut on a character boundary."""
    return text.encode("utf-8")[-limit:].decode("utf-8", errors="ignore") if limit > 0 else ""


def cap(text: str, *, hint: str) -> str:
    """Bound *text* to the response size, saying how to ask for less."""
    limit = output_limit()
    total = size(text)
    if total <= limit:
        return text
    note = f"\n[NOTE] Output cut at {limit} of {total} bytes to protect your context; {hint}"
    return head(text, limit - size(note)) + note


def gh_json(repo_name: str, command: str, *, log_prefix: str, data_exit_ok: bool = False) -> tuple[Any, str]:
    """Run a ``gh … --json`` command and parse it: ``(data, "")``, or ``(None, "[ERROR] …")``."""
    original = run_in_repo(repo_name, command, log_prefix=log_prefix, truncate=False)
    out = _DATA_EXIT.sub("", original, count=1) if data_exit_ok else original
    if failed(out):
        return None, out
    try:
        return json.loads(out), ""
    except ValueError:
        # An exit 1 or 8 that carries no JSON is a real failure: keep gh's own message.
        return None, original if failed(original) else f"[ERROR] {log_prefix}: gh did not return JSON: {out[:200]!r}"


def day(iso: object) -> str:
    return str(iso or "")[:10]


def login(author: object) -> str:
    if isinstance(author, dict):
        return str(author.get("login") or author.get("name") or "unknown")
    return str(author or "unknown")


def clip(text: object, limit: int) -> str:
    """*text* cut to *limit* characters, with the size of what was dropped."""
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return f"{value[:limit]} … [{len(value) - limit} more characters]"


def newest(items: list[dict[str, Any]], key: str, count: int) -> list[dict[str, Any]]:
    """The last *count* of *items* by *key*, oldest first, so a conversation reads in order."""
    return sorted(items, key=lambda item: str(item.get(key) or ""))[-count:] if count else []


def conversation(items: list[dict[str, Any]], *, date_key: str, count: int, body_chars: int = 1_500) -> list[str]:
    """Lines for the newest *count* comments or reviews: date, author, optional state, body."""
    lines = []
    for item in newest(items, date_key, count):
        state = f" {item['state']}" if item.get("state") else ""
        body = clip(item.get("body"), body_chars)
        head = f"- [{day(item.get(date_key))}] {login(item.get('author'))}{state}"
        lines.append(f"{head}: {body}" if body else head)
    if len(items) > count:
        lines.insert(0, f"(newest {count} of {len(items)}; raise comments to see more)")
    return lines


def parse_run(run_id: str) -> tuple[str, str]:
    """``(run id, job id)`` from a run id, or an Actions URL that may name a job; the job id may be empty."""
    text = run_id.strip()
    if text.isdigit():
        return text, ""
    run = re.search(r"/runs/(\d+)", text)
    job = re.search(r"/job/(\d+)", text)
    if not run:
        raise ValueError(
            f"run_id {run_id!r} is not a run id. Pass the number (for example 26104400482) or a URL "
            "such as https://github.com/<owner>/<repo>/actions/runs/<id>."
        )
    return run.group(1), job.group(1) if job else ""


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")


def clean_log(text: str) -> str:
    """An Actions log without colour codes, per-line timestamps and the repeated ``job<TAB>step`` prefix.

    The prefix is printed once per run of lines from the same step. Every line otherwise spends about 40
    characters on it, which is most of the output of a short failure.
    """
    out: list[str] = []
    last = ""
    for raw in _ANSI.sub("", text.replace("\ufeff", "")).splitlines():
        parts = raw.split("\t", 2)
        if len(parts) == 3:
            header, line = f"{parts[0]} / {parts[1]}", parts[2]
        else:
            header, line = "", raw
        line = _TIMESTAMP.sub("", line)
        if line.startswith("##[endgroup]"):
            continue
        if header and header != last:
            out.append(f"== {header}")
            last = header
        out.append(line)
    return "\n".join(out)
