"""Email exposure dispatcher (stdlib smtplib, no new dependencies)."""

from __future__ import annotations

import re
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

from abt.contracts.types import RunResult
from abt.exposures.dispatcher import build_exposure_payload
from abt.exposures.dispatcher import exposure_dispatcher as _exposure_dispatcher
from abt.log import get_logger

logger = get_logger(__name__)

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off", ""}
_ADDR_SPLIT_RE = re.compile(r"[;,]")


def _parse_bool(value: Any, *, field_name: str, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise ValueError(f"Email dispatcher {field_name} must be a boolean, got {value!r}")


def _split_addresses(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(a).strip() for a in raw if str(a).strip()]
    text = str(raw).strip()
    if not text:
        return []
    return [addr.strip() for addr in _ADDR_SPLIT_RE.split(text) if addr.strip()]


def _default_subject(result: RunResult) -> str:
    return f"[abt] Agent run {'succeeded' if result.ok else 'failed'}"


@_exposure_dispatcher("email")
def email_dispatcher(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    """Send agent output as an email via stdlib smtplib.

    Required config:
    - ``to``: recipient address(es) — comma/semicolon-separated string (preferred; supports
      ``{{ var(...) }}`` templating), or a literal YAML list of static addresses (list items
      are never Jinja-rendered).

    Optional config:
    - ``cc`` / ``bcc``: same format as ``to``.
    - ``subject``: defaults to a status-based subject (``[abt] Agent run succeeded/failed``).
    - ``content_type``: ``plain`` (default) or ``html`` — sent through as-is, no rendering.

    Required credentials (namespace ``email``): ``host``, ``from_address``.
    Optional credentials: ``port`` (default 587, or 465 when ``use_ssl``), ``username`` /
    ``password`` (omit both for an unauthenticated relay; login requires ``use_tls`` or ``use_ssl``),
    ``use_ssl`` (default false, implicit TLS), ``use_tls`` (STARTTLS; defaults to true unless ``use_ssl`` is true —
    mutually exclusive with it), ``timeout_seconds`` (default 30).
    """
    host = str(credentials.get("host", "") or "").strip()
    if not host:
        raise ValueError("Email dispatcher requires credentials.email.host")
    from_address = str(credentials.get("from_address", "") or "").strip()
    if not from_address:
        raise ValueError("Email dispatcher requires credentials.email.from_address")

    to_addrs = _split_addresses(config.get("to"))
    if not to_addrs:
        raise ValueError("Email dispatcher requires config.to (recipient address)")
    cc_addrs = _split_addresses(config.get("cc"))
    bcc_addrs = _split_addresses(config.get("bcc"))

    username = str(credentials.get("username", "") or "").strip()
    password = str(credentials.get("password", "") or "").strip()
    if username and not password:
        raise ValueError("Email dispatcher: credentials.email.username is set but password is empty")
    if password and not username:
        raise ValueError("Email dispatcher: credentials.email.password is set but username is empty")

    use_ssl = _parse_bool(credentials.get("use_ssl"), field_name="credentials.email.use_ssl", default=False)
    use_tls = _parse_bool(credentials.get("use_tls"), field_name="credentials.email.use_tls", default=not use_ssl)
    if use_tls and use_ssl:
        raise ValueError("Email dispatcher: credentials.email.use_tls and use_ssl are mutually exclusive")
    if username and not (use_tls or use_ssl):
        raise ValueError(
            "Email dispatcher: refusing to send credentials.email.username/password over an unencrypted connection;"
            " enable credentials.email.use_tls (STARTTLS) or use_ssl (implicit TLS), or remove username and password"
        )

    port_raw = str(credentials.get("port", "") or "").strip() or ("465" if use_ssl else "587")
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise ValueError(f"Email dispatcher credentials.email.port must be an integer, got {port_raw!r}") from exc

    timeout_raw = str(credentials.get("timeout_seconds", "") or "").strip() or "30"
    try:
        timeout = float(timeout_raw)
    except ValueError as exc:
        raise ValueError(
            f"Email dispatcher credentials.email.timeout_seconds must be numeric, got {timeout_raw!r}"
        ) from exc

    subject = str(config.get("subject", "") or "").strip() or _default_subject(result)
    content_type = str(config.get("content_type", "plain") or "plain").strip().lower()
    if content_type not in {"plain", "html"}:
        raise ValueError(f"Email dispatcher config.content_type must be 'plain' or 'html', got {content_type!r}")

    payload = build_exposure_payload(result)
    msg = EmailMessage()
    msg["From"] = from_address
    msg["To"] = ", ".join(to_addrs)
    if cc_addrs:
        msg["Cc"] = ", ".join(cc_addrs)
    msg["Subject"] = subject
    if content_type == "html":
        msg.set_content(payload, subtype="html")
    else:
        msg.set_content(payload)

    all_recipients = [*to_addrs, *cc_addrs, *bcc_addrs]

    # smtplib's own default context verifies nothing, so a network attacker could downgrade or impersonate the relay
    # and read the credentials and the message.
    tls_context = ssl.create_default_context()
    smtp_cm = (
        smtplib.SMTP_SSL(host, port, timeout=timeout, context=tls_context)
        if use_ssl
        else smtplib.SMTP(host, port, timeout=timeout)
    )
    with smtp_cm as smtp:
        if use_tls:
            smtp.starttls(context=tls_context)
        if username:
            smtp.login(username, password)
        refused = smtp.send_message(msg, to_addrs=all_recipients)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)

    logger.debug(
        "Email exposure: sent %d chars to %d recipient(s) via %s:%d",
        len(payload),
        len(all_recipients),
        host,
        port,
    )


__all__ = ["email_dispatcher"]
