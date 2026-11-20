"""Centralized secrets redaction — single choke point for diagnostic output.

abt-core emits user-visible text from three places:

- **Rich CLI output** via :mod:`abt.cli._ui` (info/warn/error/step lines).
- **File logs** at ``<workspace>/logs/abt.log`` attached by :mod:`abt.cli._logging`.
- **JSON artifacts** (``run_results.json``, ``dag_summary.json``, conversation
  snapshots) written by :mod:`abt.core.components.artifact_writer`.

Redaction covers every output surface, not only dict keys that look sensitive: raw strings are
masked too (e.g. a pasted ``Authorization`` header or a mis-logged Slack token).

This module is the canonical home for all redaction logic.

Design notes:

- :func:`redact_sensitive_values` is the key-based pass.
- :func:`redact_sensitive_text` applies a *conservative* regex pass — only
  patterns unlikely to collide with legitimate prose (provider-prefixed API
  keys, ``Bearer`` headers, PEM private-key blocks, JWTs, credentials in a URL).
- :func:`redact_payload` is the combined pass used by JSON artifact writers:
  key-based redaction for sensitive slots, plus string-value scanning for
  anything that looks like a leaked credential in a free-form field.
- :class:`RedactingFormatter` applies the text pass to a handler's fully formatted
  output (message, traceback, stack, JSON fields) without touching call sites.
"""

from __future__ import annotations

import logging
import re
from typing import Any

__all__ = [
    "RedactingFormatter",
    "redact_payload",
    "redact_sensitive_text",
    "redact_sensitive_values",
]


# Split into two groups to avoid false positives:
#
# * :data:`_UBIQUITOUS_KEY_HINTS` always signal a secret when they appear as a
#   whole word component of the key (``secret_key``, ``api_password``,
#   ``authorization_header`` all match). Safe to match as prefix, suffix, or
#   standalone because the word has no legitimate metadata meaning.
# * :data:`_SUFFIX_KEY_HINTS` match only when the hint is the key itself or its
#   *suffix* — e.g. ``access_token`` matches but ``token_usage`` / ``input_tokens``
#   / ``token_count`` do not, because ``token`` is also the standard LLM count
#   unit. Historical callers that used raw substring matching silently redacted
#   those counter fields; C9's wider adoption turned that noise into real data
#   corruption in ``run_results.json``.
_UBIQUITOUS_KEY_HINTS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "apikey",
    "api_key",
    "authorization",
    "credential",
    "credentials",
)
_SUFFIX_KEY_HINTS: tuple[str, ...] = ("token",)

_REDACTED = "***"

_SENSITIVE_KEY_RE = re.compile(
    r"(?:"
    # Ubiquitous hints: bounded on both sides (start/end or ``_``).
    r"(?:^|_)(?:" + "|".join(re.escape(h) for h in _UBIQUITOUS_KEY_HINTS) + r")(?:$|_)"
    r"|"
    # Suffix-only hints: key equals the hint or ends with ``_<hint>``.
    r"(?:^|_)(?:" + "|".join(re.escape(h) for h in _SUFFIX_KEY_HINTS) + r")$"
    r")",
    re.IGNORECASE,
)


def _key_looks_sensitive(key: Any) -> bool:
    norm = str(key).replace("-", "_")
    return bool(_SENSITIVE_KEY_RE.search(norm))


# Regex patterns for high-confidence secret markers. Each pattern must:
# 1. Anchor on a provider-specific prefix or well-defined structural cue.
# 2. Require enough trailing entropy that false positives in prose are rare.
#
# Prefix boundary uses ``(?<![A-Za-z0-9])`` (not ``\b``) so tokens adjacent to
# ``_`` or ``=`` still match — e.g. ``GH_TOKEN=gho_…`` or a pathological
# ``..._gho_…`` snippet. ``\b`` treats ``_`` as a word char and would silently
# miss those. Trailing boundary uses ``(?![A-Za-z0-9])`` for symmetry; where
# the body can contain ``_`` / ``-`` we include them explicitly.
_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private keys (any flavor). Greedy between BEGIN/END markers.
    re.compile(
        r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
        r".*?-----END (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----",
        re.DOTALL,
    ),
    # GitHub tokens (classic PAT, OAuth, server-to-server, refresh, user-to-server).
    re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9])"),
    # GitHub fine-grained PAT.
    re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{80,}(?![A-Za-z0-9_])"),
    # Slack tokens (bot, user, refresh, workflow) and app-level tokens (``xapp-1-…``).
    re.compile(r"(?<![A-Za-z0-9])xox[baprse]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])"),
    re.compile(r"(?<![A-Za-z0-9])xapp-[A-Za-z0-9-]{10,}(?![A-Za-z0-9-])"),
    # Databricks personal access tokens: ``dapi`` + 32 hex (+ optional ``-<n>`` workspace suffix).
    re.compile(r"(?<![A-Za-z0-9])dapi[0-9a-f]{32}(?:-\d+)?(?![A-Za-z0-9])"),
    # Google API keys.
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_\-]{35}(?![A-Za-z0-9_\-])"),
    # Hugging Face and npm access tokens.
    re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{34,}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])"),
    # Atlassian Bitbucket app passwords / repository access tokens.
    re.compile(r"(?<![A-Za-z0-9])ATBB[A-Za-z0-9_\-=]{20,}(?![A-Za-z0-9_\-=])"),
    # Anthropic keys.
    re.compile(r"(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_\-]{20,}(?![A-Za-z0-9_\-])"),
    # OpenAI-style keys (``sk-`` + 32+ chars, and project-scoped ``sk-proj-``).
    re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-])"),
    # Atlassian API tokens (Bitbucket/Jira/Confluence cloud).
    re.compile(r"(?<![A-Za-z0-9])ATATT3x[A-Za-z0-9_\-=]{10,}(?![A-Za-z0-9_\-=])"),
    # AWS access key IDs (IAM, STS temporary).
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA|AIDA|AGPA|ANPA|ANVA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    # JWTs — three base64url-encoded segments separated by dots.
    re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+(?![A-Za-z0-9_\-])"),
    # ``Authorization: Bearer <tok>`` / ``Bearer <tok>`` in headers.
    re.compile(r"(?i)\bBearer[ \t]+[A-Za-z0-9_\-.=+/:]{16,}"),
)


# Patterns that name the secret before it — ``key<delimiter>value`` — replace only the value. Redaction runs
# over the *formatted* line, and under ``ABT_JSON_LOGGING`` that is already JSON, with the key's quotes,
# the ``:`` and any escaping (``\"``) in the text: swallowing them breaks the line for whatever parses it.
# Group 1 is the part to keep; ``\\*['"]`` is an optional quote, escaped any number of times. No value class
# below may match a backslash or a quote, for the same reason.
_KEYED_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # AWS STS session token, as a header (botocore's request repr, ``X-Amz-Security-Token: b'…'``). The
    # AKIA/ASIA rule above only covers the key id, not this blob.
    re.compile(r"(?i)(x-amz-security-token(?:\\*['\"])?[ \t]*[:=][ \t]*b?(?:\\*['\"])?)[A-Za-z0-9+/=_%\-]{16,}"),
    # SigV4 request signature: standalone ``Signature=<hex>`` in an ``Authorization`` header, or the whole
    # ``X-Amz-Signature=`` marker — not ``my-signature=``, which is somebody else's word.
    re.compile(r"(?i)((?<![A-Za-z0-9_\-])(?:x-amz-)?signature=)[0-9a-f]{64}(?![A-Za-z0-9])"),
    # ``Authorization: Basic <b64>``, also as a header pair (``(b'authorization', b'Basic …')``) or with the value
    # on the next line. ``Basic`` is an everyday word (a project, a profile), so it only counts as a credential
    # right after an ``Authorization`` key.
    re.compile(r"(?i)(\bauthorization(?:\\*['\"])?[ \t]*[:=,][ \t\r\n]*b?(?:\\*['\"])?Basic[ \t]+)[A-Za-z0-9+/=]{16,}"),
    # git's ``http.<url>.extraheader`` holds a whole header line (``Authorization: Basic …``, ``PRIVATE-TOKEN: …``),
    # as ``git var -l`` or a trace prints it; mask the value whatever the header is, to the end of the line.
    re.compile(r"(?i)(extraheader[ \t]*=[ \t]*)[^\r\n\\\"']+"),
    # Slack incoming-webhook / workflow URLs: the path after the host is the secret.
    re.compile(r"(?i)(hooks\.slack\.com/(?:services|workflows|triggers)/)[A-Za-z0-9/_\-]{8,}"),
)

# ``NAME<delimiter>value`` where NAME ends in a credential word (``JIRA_API_TOKEN=…``, ``x-api-key: …``,
# ``"client_secret": "…"``, ``AccountKey=…``): covers the vendor-specific variable names no prefix rule
# can anchor on (Datadog hex keys, AWS secret access keys, Jira/Confluence tokens). The name must *end*
# with the word, so ``max_tokens=`` / ``token_usage:`` (LLM accounting) and ``tokens`` never match.
# Group 1 is the name and delimiter, kept; the value follows.
_CREDENTIAL_WORD = (
    r"(?:api[_-]?key|app(?:lication)?[_-]?key|(?:secret|access|private|signing|encryption|account|shared[_-]?access)"
    r"[_-]?key|secret|auth[_-]?token|token|password|passwd)"
)
# camelCase names (``accessToken``, ``clientSecret``): a capitalised word after a lowercase letter or digit.
_CAMEL_CREDENTIAL_WORD = (
    r"(?-i:(?<=[a-z0-9])(?:ApiKey|AppKey|AccessKey|SecretKey|PrivateKey|SigningKey|EncryptionKey|AccountKey"
    r"|Secret|AuthToken|Token|Password|Passwd))"
)
# The word is the end of the name, so it starts the name or follows a ``_.-`` separator. Checked with a
# lookbehind rather than by matching the name's earlier segments, which backtracks quadratically on a long
# run of short segments (a hex dump, a dotted chain) in a log line.
_ASSIGNED_CREDENTIAL = re.compile(
    r"(?i)((?:(?:(?<![A-Za-z0-9])|(?<=[_.\-]))" + _CREDENTIAL_WORD + "|" + _CAMEL_CREDENTIAL_WORD + r")"
    r"(?:\\*['\"])?[ \t]*[:=][ \t]*)"
    # A quoted value runs to its closing quote, so a passphrase with spaces is masked whole; an unquoted one
    # stops at whitespace, which cannot be told from the prose that follows it. Inside a plain quote a
    # backslash escapes the next character; inside an already-escaped quote (JSON in a string) it cannot.
    r"(?:(\\+['\"])([^'\"\\]{8,})(?=\\+['\"])"
    r"|(['\"])((?:[^'\"\\]|\\.){8,})(?=\4)"
    r"|(\\*['\"])?([^\s'\"\\,;&<>)\]}]{8,}))"
)
# Values that are words, not secrets: English that follows a colon in an error message, or a redaction already
# applied. A genuine secret is nearly always long or carries a digit.
_PROSE_VALUE_MAX_LEN = 20


def _mask_assigned_credential(match: re.Match[str]) -> str:
    if match.group(2):
        quote, value = match.group(2), match.group(3)
    elif match.group(4):
        quote, value = match.group(4), match.group(5)
    else:
        quote, value = match.group(6) or "", match.group(7)
    if value.startswith(("*", "$", "{")) or not (len(value) >= _PROSE_VALUE_MAX_LEN or any(c.isdigit() for c in value)):
        return match.group(0)
    return match.group(1) + quote + _REDACTED


# Credentials carried in a URL, whichever provider issued them. httpx logs every request URL at INFO and
# nothing in a URL has a provider prefix to anchor on, so these key on the *name* instead: the query
# parameter's, reusing :func:`_key_looks_sensitive`, or the userinfo password's position.
#
# Query strings add names that are credentials there but far too generic to mask anywhere else: ``key``
# (how Google's REST APIs and many others take an API key) and ``auth`` must match whole, since
# ``cache_key``/``sort_key`` are not secrets; ``sig``/``signature`` match as the last component so the
# vendor-prefixed forms (``X-Amz-Signature``, ``X-Goog-Signature``, ``sig`` on Azure SAS) are caught too.
_URL_QUERY_EXACT_NAMES = frozenset({"key", "auth"})
_URL_QUERY_SIGNATURE_NAMES = frozenset({"sig", "signature"})
_URL_QUERY_PARAM = re.compile(r"(?<=[?&])([A-Za-z0-9_.\-]+)=([^&\s\\\"'<>#]+)")
# ``scheme://user:password@host`` — the password only; the user and host stay.
_URL_USERINFO_PASSWORD = re.compile(r"(?<=://)([^/\s:@\\\"']*):[^/\s@\\\"']+(?=@)")


def _url_query_name_is_credential(name: str) -> bool:
    norm = name.lower().replace("-", "_")
    return (
        norm in _URL_QUERY_EXACT_NAMES
        or norm.rpartition("_")[2] in _URL_QUERY_SIGNATURE_NAMES
        or _key_looks_sensitive(norm)
    )


def _mask_url_query_param(match: re.Match[str]) -> str:
    name = match.group(1)
    return f"{name}={_REDACTED}" if _url_query_name_is_credential(name) else match.group(0)


def _keep_prefix(match: re.Match[str]) -> str:
    return match.group(1) + _REDACTED


def redact_sensitive_values(obj: Any) -> Any:
    """Deep-copy dict/list/tuple structures, masking values under sensitive keys.

    Keys are matched case-insensitively (with ``-``/``_`` normalized) against
    the module's sensitive-key hints, using **component-boundary** matching rather
    than raw substring matching to avoid false positives on LLM accounting
    fields:

    * Ubiquitous hints (``password``, ``secret``, ``api_key``, ``authorization``,
      ``credentials``, …) match whenever they appear as an underscore-delimited
      component of the key — so ``secret_key``, ``api_password`` and
      ``password_reset_flow`` all match (we prefer false positives over leaking
      a credential that happens to be nested under a descriptive key name).
    * ``token`` matches **suffix-only** — ``access_token`` and ``gh_token`` match,
      ``token_usage`` / ``input_tokens`` / ``token_count`` do not. This carve-out
      exists purely to keep LLM accounting fields out of the redactor.

    Matched values are replaced by ``"***"``; every other value is recursed
    into. Scalars are returned unchanged.

    This is the B8-era contract, kept intact so callers such as
    ``abt.infra.stream_adapter._tool_args_preview`` keep working.
    """
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if _key_looks_sensitive(k):
                out[k] = _REDACTED
            else:
                out[k] = redact_sensitive_values(v)
        return out
    if isinstance(obj, list):
        return [redact_sensitive_values(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(redact_sensitive_values(x) for x in obj)
    return obj


def redact_sensitive_text(text: str) -> str:
    """Mask high-confidence secret patterns in a free-form string.

    Conservative by design: provider-prefixed API keys, ``Bearer`` / ``Authorization: Basic``
    auth headers, ``NAME=value`` assignments whose name ends in a credential word, JWTs, PEM private-key blocks, AWS signed-request secrets and
    credentials inside a URL (credential-named query parameters, a userinfo
    password) are matched. Plain prose and identifiers (agent names, filesystem
    paths, the rest of a URL) are left alone.

    Non-string inputs are coerced via ``str(text)``; callers should still prefer
    :func:`redact_payload` for structured data.
    """
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text
    # URL rules first: they keep the parameter name (``key=***``), which the whole-match patterns below
    # would otherwise swallow.
    text = _URL_QUERY_PARAM.sub(_mask_url_query_param, text)
    text = _URL_USERINFO_PASSWORD.sub(rf"\1:{_REDACTED}", text)
    for keyed in _KEYED_TEXT_PATTERNS:
        text = keyed.sub(_keep_prefix, text)
    for pattern in _TEXT_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return _ASSIGNED_CREDENTIAL.sub(_mask_assigned_credential, text)


def redact_payload(obj: Any) -> Any:
    """Combined redaction pass used by JSON artifact / trace writers.

    Applies :func:`redact_sensitive_values` (key-based masking) and additionally
    routes every remaining string through :func:`redact_sensitive_text` so a
    credential leaked into a free-form field (``text``, ``prompt``,
    ``final_output``, ``error.message``) is still caught.
    """
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if _key_looks_sensitive(k):
                out[k] = _REDACTED
            else:
                out[k] = redact_payload(v)
        return out
    if isinstance(obj, list):
        return [redact_payload(x) for x in obj]
    if isinstance(obj, tuple):
        return tuple(redact_payload(x) for x in obj)
    if isinstance(obj, str):
        return redact_sensitive_text(obj)
    return obj


class RedactingFormatter(logging.Formatter):
    """Wrap a handler's formatter and run :func:`redact_sensitive_text` over its whole output.

    Redacting the *formatted* line — not just ``record.getMessage()`` — also covers the
    exception traceback (``logger.exception`` with a token in the exception message),
    ``stack_info`` and every extra field a structured formatter
    (:class:`abt.log.JsonLineFormatter`) serializes. Fitted on the console and
    ``<workspace>/logs/abt.log`` handlers by :mod:`abt.infra.cli_logging`.
    """

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self._inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return redact_sensitive_text(self._inner.format(record))
