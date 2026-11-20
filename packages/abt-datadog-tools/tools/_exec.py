"""Credential resolution, validation pipeline, and ``pup`` execution.

Shared by every datadog tool (curated and generic) so all of them produce identical error
wording and none reimplements the safety checks. Validation errors double as discovery: with
no separate help tool, a wrong domain, command or flag answers with what would have worked.
"""

from __future__ import annotations

import json

from abt.packages.cli_runner import ensure_binary, run_argv
from abt.packages.tool_exec import EXEC_TIMEOUT

from . import _policy
from ._env import pup_env
from ._spec import SpecError, UnknownDomainError, domain_names, domain_spec, find_command, list_commands

_DEFAULT_SITE = "datadoghq.com"

# ~25k tokens, the ceiling Anthropic's tool guidance recommends. Datadog JSON measured ~3 characters per
# token (a 18 KB span page was ~6k tokens). The shared 500 KB cap is ~165k tokens, which one verbose log
# or span search reaches on its own.
_MAX_RESPONSE_CHARS = 75_000


class ValidationError(Exception):
    """Raised for any policy/spec rejection; callers format it as ``[ERROR] ...``."""


def _dd_env() -> dict[str, str]:
    from abt.runtime_context import get_profile

    creds = get_profile().get_credentials("datadog")
    api_key = str(creds.get("api_key", "") or "").strip()
    app_key = str(creds.get("app_key", "") or "").strip()
    if not api_key or not app_key:
        raise ValidationError(
            "credentials must include 'api_key' and 'app_key'. "
            "Add a 'datadog' namespace under credentials: in profiles.yaml."
        )
    site = str(creds.get("site", "") or "").strip() or _DEFAULT_SITE
    return {**pup_env(), "DD_API_KEY": api_key, "DD_APP_KEY": app_key, "DD_SITE": site}


def _available_domains() -> str:
    try:
        names = [n for n in domain_names() if not _policy.is_denied_domain(n)]
    except SpecError:
        return ""
    return f" Available domains: {', '.join(names)}."


def _catalog(spec: dict, *, write: bool) -> str:
    """One line per command this tool may run in the domain, for steering a wrong or empty command."""
    wanted = "write" if write else "read"
    lines = [f"  {c['full_path']} — {c['description']}" for c in list_commands(spec) if _policy.classify(c) == wanted]
    return "\n".join(lines) or "  (none — use the other tool for this domain)"


def _usage(entry: dict, *, write: bool) -> str:
    """Positional args and declared flags of one command, for steering a wrong flag."""
    parts = [f"{entry['full_path']}"]
    parts += [f"<{a.get('name')}>" for a in entry.get("args") or []]
    flags = [
        f"  {f['name']} ({f.get('type', 'string')}"
        f"{', default ' + str(f['default']) if f.get('default') not in (None, '') else ''}"
        f"{', required' if f.get('required') else ''}) {str(f.get('description') or '').strip()}"
        for f in entry.get("flags") or []
        if write or f.get("name") not in _policy.read_blocked_flags()
    ]
    return " ".join(parts) + ("\nFlags:\n" + "\n".join(flags) if flags else " (no flags)")


def _validate(domain: str, command: str, *, write: bool) -> dict:
    """Run the full policy workflow; return the resolved command spec entry or raise."""
    domain = domain.strip()
    if not domain:
        raise ValidationError(f"domain must not be empty.{_available_domains()}")
    if _policy.is_denied_domain(domain):
        raise ValidationError(
            f"domain {domain!r} is not accessible through this package "
            f"(credential, identity, or local-execution surface).{_available_domains()}"
        )
    try:
        spec = domain_spec(domain)
    except UnknownDomainError as exc:
        raise ValidationError(f"{exc}{_available_domains()}") from exc
    except SpecError as exc:
        raise ValidationError(str(exc)) from exc

    entry = find_command(spec, command)
    if entry is None:
        problem = f"has no command {command!r}" if command.strip() else "needs a command"
        raise ValidationError(f"{domain!r} {problem}. Commands available here:\n{_catalog(spec, write=write)}")

    kind = _policy.classify(entry)
    if write and kind == "read":
        raise ValidationError(f"{entry['full_path']!r} is a read-only command; use datadog_read instead.")
    if not write and kind == "write":
        raise ValidationError(f"{entry['full_path']!r} is a write command; use datadog_write instead.")

    return entry


def run_pup(domain: str, command: str, arguments: list[str], *, write: bool, jq: str = "") -> str:
    """Validate, then execute ``pup <domain> <command> <arguments>``; return tool output text.

    *jq* is a projection written by this package, never by the agent: pup evaluates it in-process
    and it can read the process environment (``env.DD_API_KEY``), so agent-supplied ``--jq`` stays blocked.
    """
    tokens = [str(a) for a in arguments or []]
    try:
        entry = _validate(domain, command, write=write)

        blocked = _policy.blocked_global_flag(tokens)
        if blocked:
            raise ValidationError(f"{blocked!r} is reserved by this package and cannot be passed in arguments.")

        if not write:
            local_file = _policy.read_blocked_flag(tokens)
            if local_file:
                raise ValidationError(
                    f"{local_file!r} reads or writes local files and is not available through datadog_read."
                )

        unknown = _policy.unknown_flag(entry, tokens)
        if unknown:
            name, suggestion = unknown
            hint = f" Did you mean {suggestion!r}?" if suggestion else ""
            if not name.startswith("--"):
                hint += " Short flags are not accepted; write a value that starts with '-' as --flag=-value."
            raise ValidationError(f"unknown flag {name!r}.{hint} Usage: {_usage(entry, write=write)}")

        env = _dd_env()
    except ValidationError as exc:
        return f"[ERROR] {exc}"

    missing = ensure_binary("pup")
    if missing:
        return f"[ERROR] pup: {missing}. Install pup: https://docs.datadoghq.com/cli/"

    argv = ["pup", "--output", "json", *domain.strip().split(), *command.strip().split(), *tokens]
    if jq:
        argv.append(f"--jq={jq}")
    if write:
        argv.append("--yes")
    else:
        # Defense in depth beyond our own spec-derived classification: pup's own --read-only
        # flag rejects the write client-side before any network call, verified live against
        # `monitors delete` with valid-looking credentials — confirmed as a real request-blocking
        # check, not just a hint. Covers the case where pup's `read_only` metadata is wrong for
        # some command we haven't reclassified.
        argv.append("--read-only")

    output = run_argv(argv, timeout=EXEC_TIMEOUT, env=env, env_prefix="ABT_DATADOG")
    if not output.strip():
        # Safe to call this a success only because run_argv never returns "" for a failed exit.
        return f"'{domain.strip()} {command.strip()}' succeeded and returned no output."
    if "[OUTPUT TRUNCATED" in output:
        return (
            "[NOTE] Response was truncated, so it is not valid JSON below this line — narrow "
            "the request (smaller limit, a tighter query/filter, a shorter time range, or an "
            "aggregate instead of a raw fetch) and retry.\n\n" + output[:_MAX_RESPONSE_CHARS]
        )
    return _cap(_present(_translate_error(output, domain=domain, command=command)))


def _cap(text: str) -> str:
    if len(text) <= _MAX_RESPONSE_CHARS:
        return text
    return (
        text[:_MAX_RESPONSE_CHARS]
        + f"\n[NOTE] Response cut at {_MAX_RESPONSE_CHARS} of {len(text)} characters to protect your context; "
        "the JSON above ends mid-record. Narrow the request: a smaller limit, a tighter query, a shorter time "
        "range, or an aggregate instead of a raw fetch."
    )


def _present(output: str) -> str:
    """Compact pup's success envelope and say so when more results exist beyond this page.

    pup's JSON is indented; minifying it saves roughly a quarter of the tokens. ``metadata.truncated``
    is the only signal that a page is incomplete, and a model reading raw JSON easily misses it.
    """
    try:
        envelope = json.loads(output)
    except ValueError:
        return output
    if not isinstance(envelope, dict) or not isinstance(envelope.get("metadata"), dict):
        return output
    # Metadata first: if _cap cuts the text, it trims the tail of data and keeps the paging cursor.
    ordered = {"status": envelope.get("status"), "metadata": envelope["metadata"]}
    ordered.update({k: v for k, v in envelope.items() if k not in ordered})
    text = json.dumps(ordered, separators=(",", ":"), ensure_ascii=False)
    if envelope["metadata"].get("truncated"):
        text += (
            "\n[MORE RESULTS] This is one page. Fetch the next as metadata.next_action describes, "
            "or narrow the request (tighter query, shorter time range, or an aggregate)."
        )
    return text


def _translate_error(output: str, *, domain: str, command: str) -> str:
    """Collapse raw pup/HTTP error blobs into short, operation-neutral messages.

    Never echoes credentials. Anchored on pup's own ``ResponseError(ResponseContent { status:
    N`` wrapper rather than a bare "status: N" substring, since successful JSON output (e.g. log
    or event bodies) can legitimately contain that phrase as data — a bare substring match would
    mangle a valid result into a fake rejection.
    """
    if "ResponseError(ResponseContent" not in output:
        return output
    if "status: 403" in output:
        return (
            f"[ERROR] Datadog rejected '{domain} {command}' with HTTP 403 — the app key may "
            "lack the required permission, or the API and app keys may belong to different orgs. "
            "This is a credentials problem: retrying, with this or another tool, will not help."
        )
    if "status: 401" in output:
        return (
            f"[ERROR] Datadog rejected '{domain} {command}' with HTTP 401 — credentials were not accepted. "
            "Retrying will not help."
        )
    if "status: 429" in output:
        return (
            f"[ERROR] Datadog rate-limited '{domain} {command}' (HTTP 429). "
            "Reduce query frequency or narrow the request."
        )
    return output


__all__ = ["ValidationError", "run_pup"]
