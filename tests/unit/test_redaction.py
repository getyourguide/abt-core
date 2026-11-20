"""Unit tests for :mod:`abt.infra.redaction` (C9 — centralized secrets redaction)."""

from __future__ import annotations

import base64
import json
import logging
import secrets
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.cli._ui import error, info, plain, warn
from abt.core.components.artifact_writer import (
    write_conversation_artifact,
    write_dag_summary_json,
    write_run_results_artifact,
)
from abt.core.components.types import RunResult
from abt.infra.redaction import (
    RedactingFormatter,
    redact_payload,
    redact_sensitive_text,
    redact_sensitive_values,
)


def _cat(*parts: str) -> str:
    """Join fragments at run time: the source then holds no secret-shaped literal for scanners to flag."""
    return "".join(parts)


# ---------------------------------------------------------------------------
# redact_sensitive_values — dict-key contract (preserved from debug_log era)
# ---------------------------------------------------------------------------


def test_redact_sensitive_values_nested_dict() -> None:
    raw = {
        "description": "hello",
        "nested": {"api_token": "secret123", "ok": 1},
        "Authorization": "Bearer x",
        "list": [{"password": "p", "safe": 2}],
    }
    out = redact_sensitive_values(raw)
    assert out["description"] == "hello"
    assert out["nested"]["api_token"] == "***"
    assert out["nested"]["ok"] == 1
    assert out["Authorization"] == "***"
    assert out["list"][0]["password"] == "***"
    assert out["list"][0]["safe"] == 2


def test_redact_sensitive_values_hyphen_normalization_and_case() -> None:
    out = redact_sensitive_values({"API-KEY": "v", "Api_Key": "w", "apikey": "x"})
    assert out == {"API-KEY": "***", "Api_Key": "***", "apikey": "***"}


def test_redact_sensitive_values_ubiquitous_hints_match_prefix_and_suffix() -> None:
    """``secret`` / ``credential`` / ``password`` are always-secret words — they
    match as prefix, suffix, or whole key component."""
    raw = {
        "secret_key": "s",
        "aws_secret_access_key": "s",
        "my_password": "p",
        "password": "p",
        "credential_store": "c",
        "safe_description": "ok",
    }
    out = redact_sensitive_values(raw)
    assert out["secret_key"] == "***"
    assert out["aws_secret_access_key"] == "***"
    assert out["my_password"] == "***"
    assert out["password"] == "***"
    assert out["credential_store"] == "***"
    assert out["safe_description"] == "ok"


def test_redact_sensitive_values_preserves_token_count_fields() -> None:
    """``input_tokens`` / ``output_tokens`` are counts, not secrets — key match
    must use word boundaries, not naive substring. Regression guard for the
    ``run_results.json`` artifact pass introduced in C9."""
    raw = {
        "input_tokens": 11,
        "output_tokens": 22,
        "total_input_tokens": 33,
        "total_output_tokens": 44,
        "token_usage": {"input_tokens": 1, "output_tokens": 2},
        "access_token": "ghp_secret",
    }
    out = redact_sensitive_values(raw)
    assert out["input_tokens"] == 11
    assert out["output_tokens"] == 22
    assert out["total_input_tokens"] == 33
    assert out["total_output_tokens"] == 44
    assert out["token_usage"] == {"input_tokens": 1, "output_tokens": 2}
    assert out["access_token"] == "***"


def test_redact_sensitive_values_tuple_preserved() -> None:
    out = redact_sensitive_values(({"token": "t"}, 1, "x"))
    assert isinstance(out, tuple)
    assert out[0] == {"token": "***"}
    assert out[1:] == (1, "x")


# ---------------------------------------------------------------------------
# redact_sensitive_text — conservative regex pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "a" * 36,
        "gho_" + "B" * 40,
        "github_pat_" + "x" * 80,
        "xoxb-1234567890-ABCDEFGH",
        "sk-ant-api03-" + "z" * 30,
        "sk-" + "k" * 40,
        "sk-proj-" + "k" * 32,
        "ATATT3xFfGF0abcdefghijklmnop",
        "AKIAIOSFODNN7EXAMPLE",
        "ASIAIOSFODNN7EXAMPLE",
        "eyJhbGciOi.eyJzdWIiOi.SflKxwR",
    ],
)
def test_redact_sensitive_text_masks_known_tokens(secret: str) -> None:
    masked = redact_sensitive_text(f"credential={secret} in message")
    assert secret not in masked
    assert "***" in masked


def test_redact_sensitive_text_masks_bearer_header() -> None:
    masked = redact_sensitive_text("Authorization: Bearer abcdef0123456789xyzxyz")
    assert "abcdef0123456789xyzxyz" not in masked
    assert "Authorization:" in masked


def test_redact_sensitive_text_masks_basic_header() -> None:
    masked = redact_sensitive_text("Authorization: Basic dXNlcjpwYXNzd29yZDE=")
    assert "dXNlcjpwYXNzd29yZDE=" not in masked


_FAKE_SESSION_TOKEN = "IQoJb3JpZ2luX2VjEXAMPLE" + "a1B2c3D4/e5F6+g7H8=" * 4
_FAKE_SIGNATURE = "0123456789abcdef" * 4


def test_redact_sensitive_text_masks_botocore_signed_request_dump() -> None:
    """botocore logs the prepared request (headers as a Python repr) at DEBUG."""
    line = (
        "Sending http request: <AWSPreparedRequest method=POST, headers={'Content-Type': b'application/json', "
        f"'X-Amz-Security-Token': b'{_FAKE_SESSION_TOKEN}', "
        "'Authorization': b'AWS4-HMAC-SHA256 Credential=ASIAIOSFODNN7EXAMPLE/20261021/eu-west-1/bedrock/aws4_request, "
        f"SignedHeaders=host;x-amz-date, Signature={_FAKE_SIGNATURE}'}}>"
    )
    masked = redact_sensitive_text(line)
    assert _FAKE_SESSION_TOKEN not in masked
    assert _FAKE_SIGNATURE not in masked
    assert "Content-Type" in masked and "SignedHeaders=host;x-amz-date" in masked


@pytest.mark.parametrize(
    "text",
    [
        f"x-amz-security-token: {_FAKE_SESSION_TOKEN}",
        f"https://bucket.s3.amazonaws.com/k?X-Amz-Security-Token={_FAKE_SESSION_TOKEN}&X-Amz-Expires=60",
        f"https://bucket.s3.amazonaws.com/k?X-Amz-Signature={_FAKE_SIGNATURE}",
    ],
)
def test_redact_sensitive_text_masks_presigned_and_header_forms(text: str) -> None:
    masked = redact_sensitive_text(text)
    assert _FAKE_SESSION_TOKEN not in masked
    assert _FAKE_SIGNATURE not in masked


@pytest.mark.parametrize(
    "safe",
    [
        "the X-Amz-Security-Token header is required for temporary credentials",
        "Signature=deadbeef",
        "X-Amz-Security-Token: short",
        "ECDSA Signature=" + "z" * 64,
        f"my-signature={_FAKE_SIGNATURE}",
        f"x_signature={_FAKE_SIGNATURE}",
    ],
)
def test_redact_sensitive_text_leaves_aws_lookalikes_alone(safe: str) -> None:
    assert redact_sensitive_text(safe) == safe


_HEX32 = "0123456789abcdef" * 2


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"workspace token dapi{_HEX32} expired", f"dapi{_HEX32}"),
        (f"dapi{_HEX32}-2", f"dapi{_HEX32}"),
        ("app token " + _cat("xapp-", "1-A0123456789-1234567890123-abcdef0123456789abcdef"), "abcdef0123456789abcdef"),
        (
            "POST " + _cat("https://hooks.slack.com/services/", "T01234567/B01234567/abcdEFGH0123456789abcdEFG"),
            "abcdEFGH0123456789",
        ),
        ("key AIza" + "Sy" + "A" * 33, "A" * 33),
        ("hf_" + "aB3" * 12, "aB3" * 12),
        ("npm_" + "x9Y" * 12, "x9Y" * 12),
        ("repo token ATBB" + "q7R" * 8, "q7R" * 8),
        (f"DD_API_KEY={_HEX32}", _HEX32),
        (f"DD-APPLICATION-KEY: {_HEX32}01234567", _HEX32),
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI"),
        (_cat("JIRA_API_TOKEN=", "ABCdef123456ghIJKlmn"), "ABCdef123456ghIJKlmn"),
        (_cat("x-api-key: ", "0123456789abcdef"), "0123456789abcdef"),
        ("password: hunter2hunter2", "hunter2hunter2"),
        ('{"client_secret": "s3cr3tV4lu3xyz"}', "s3cr3tV4lu3xyz"),
        (_cat("{'token': '", "abcd1234efgh", "'}"), "abcd1234efgh"),
        (
            _cat(
                "AccountKey=",
                "abc123+/def456ghi789jkl012mno345pqr678stu901vwx234yz567890ABCDEFGHIJKLMNOPQR==;EndpointSuffix=x",
            ),
            "abc123+/def456",
        ),
    ],
)
def test_redact_sensitive_text_masks_vendor_credentials(text: str, secret: str) -> None:
    masked = redact_sensitive_text(text)
    assert secret not in masked
    assert "***" in masked


def test_redact_sensitive_text_keeps_the_name_and_structure_of_an_assignment() -> None:
    assert redact_sensitive_text(_cat("DD_API_KEY=", "0123456789abcdef0123456789abcdef")) == "DD_API_KEY=***"
    assert (
        redact_sensitive_text('{"password": "hunter2hunter2", "user": "ada"}') == '{"password": "***", "user": "ada"}'
    )
    assert "EndpointSuffix=core.windows.net" in redact_sensitive_text(
        _cat("AccountKey=", "abc123+/def456ghi789jkl012mno345==;EndpointSuffix=core.windows.net")
    )


@pytest.mark.parametrize(
    "safe",
    [
        "max_tokens=4096",
        "token_usage: 123456789",
        "my_token_count=12345678",
        "tokens=12345678",
        "Missing token: SLACK_BOT_TOKEN",
        "password: required",
        "api_key: None",
        "secret: ***",
        "token=${SLACK_TOKEN}",
        "hf_cache_dir",
        "npm_package_name",
        "AIzaShort",
        "ATBBshort",
        "dapi-style identifiers",
        "https://hooks.slack.com/docs/intro",
    ],
)
def test_redact_sensitive_text_leaves_credential_lookalikes_alone(safe: str) -> None:
    assert redact_sensitive_text(safe) == safe


def test_basic_is_a_credential_only_in_an_authorization_header() -> None:
    plan = "  project: basic  root=/private/tmp/claude-502/-Users-someone-gitrepos/scratchpad/proj/basic"
    assert redact_sensitive_text(plan) == plan
    assert redact_sensitive_text("Basic authentication is supported by this server") == (
        "Basic authentication is supported by this server"
    )
    assert redact_sensitive_text("Authorization: Basic dXNlcjpwYXNzd29yZDE=") == "Authorization: Basic ***"
    assert redact_sensitive_text("'Authorization': b'Basic dXNlcjpwYXNzd29yZDE='") == "'Authorization': b'Basic ***'"


_URL_SECRET = _cat("Q1w2E3r4T5y6U7i8O9p0", "A1s2D3f4G5h6J")


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        (f"https://api.example.com/v1/models/m:generate?key={_URL_SECRET}", "?key=***"),
        (f"https://api.example.com/search?q=1&api_key={_URL_SECRET}&page=2", "?q=1&api_key=***&page=2"),
        (f"https://api.example.com/cb?access_token={_URL_SECRET}", "?access_token=***"),
        (f"https://api.example.com/cb?client_secret={_URL_SECRET}&state=ok", "?client_secret=***&state=ok"),
        (f"https://acct.blob.core.windows.net/c/b?sv=2022&sig={_URL_SECRET}&se=2026", "&sig=***&se=2026"),
        (f"https://b.s3.amazonaws.com/k?X-Amz-Signature={_URL_SECRET}&X-Amz-Expires=60", "X-Amz-Signature=***&X-Amz"),
        (f"https://api.example.com/x?auth={_URL_SECRET}", "?auth=***"),
    ],
)
def test_redact_sensitive_text_masks_credentials_in_url_query(url: str, kept: str) -> None:
    """Provider-agnostic: no prefix to anchor on, so the parameter name decides — and stays readable."""
    masked = redact_sensitive_text(url)
    assert _URL_SECRET not in masked
    assert kept in masked


@pytest.mark.parametrize(
    "safe",
    [
        "https://api.example.com/items?q=1&page=2&sort_key=name&cache_key=abc&public_key=pk",
        "https://api.example.com/items?token_count=5&monkey=1&keys=2&signature_algorithm=sha256",
        "key=value outside a url, and sig=abc too",
        "GET /health?verbose=true",
    ],
)
def test_redact_sensitive_text_leaves_benign_url_params_alone(safe: str) -> None:
    assert redact_sensitive_text(safe) == safe


def test_redact_sensitive_text_masks_url_userinfo_password() -> None:
    assert redact_sensitive_text("GET https://svc:hunter2pass@host.example/x") == "GET https://svc:***@host.example/x"
    assert redact_sensitive_text("redis://:hunter2pass@cache:6379/0") == "redis://:***@cache:6379/0"


@pytest.mark.parametrize(
    "safe",
    [
        "ssh://git@github.com:22/org/repo.git",
        "https://host.example:8443/path",
        "mailto://a@b.example",
        "a@b.example:443",
    ],
)
def test_redact_sensitive_text_leaves_urls_without_a_password_alone(safe: str) -> None:
    assert redact_sensitive_text(safe) == safe


def test_httpx_request_line_is_masked_in_the_run_log(tmp_path: Path) -> None:
    """httpx logs every request URL at INFO; root capture records INFO from any logger (a project tool's call)."""
    from abt.infra.cli_logging import cli_file_log_capture

    url = f"https://maps.example.com/geocode?address=berlin&key={_URL_SECRET}"
    with cli_file_log_capture(tmp_path):
        logging.getLogger("httpx").info('HTTP Request: %s %s "%s"', "GET", url, "HTTP/1.1 200 OK")
    text = (tmp_path / "logs" / "abt.log").read_text()
    assert "HTTP Request: GET https://maps.example.com/geocode?address=berlin&key=***" in text
    assert _URL_SECRET not in text


def test_redact_sensitive_text_keeps_the_name_of_an_aws_secret() -> None:
    masked = redact_sensitive_text(
        f"X-Amz-Signature={_FAKE_SIGNATURE} Signature={_FAKE_SIGNATURE} x-amz-security-token: {_FAKE_SESSION_TOKEN}"
    )

    assert masked == "X-Amz-Signature=*** Signature=*** x-amz-security-token: ***"


# ---------------------------------------------------------------------------
# JSON logs: redaction runs over the already-encoded line (ABT_JSON_LOGGING=1)
# ---------------------------------------------------------------------------

_JSON_SECRETS = {
    "aws-session-token": _FAKE_SESSION_TOKEN,
    "aws-signature": _FAKE_SIGNATURE,
    "url-query-key": _URL_SECRET,
    "url-userinfo-password": "hunter2pass",
    "bearer": "abcdef0123456789xyzxyz",
    "github-token": "ghp_" + "a" * 36,
    "jwt": _cat("eyJhbGciOiJIUzI1NiJ9", ".eyJzdWIiOiIxMjM0NTY3ODkwIn0", ".dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
}
_JSON_SHAPES = {
    "aws-session-token": "{'X-Amz-Security-Token': b'%s'}",
    "aws-signature": "Authorization: AWS4-HMAC-SHA256 SignedHeaders=host, Signature=%s",
    "url-query-key": "GET https://api.example.com/v1/x?key=%s",
    "url-userinfo-password": "dial redis://svc:%s@cache:6379/0",
    "bearer": "Authorization: Bearer %s",
    "github-token": "token=%s",
    "jwt": "id_token %s",
}


def _json_line(msg: str, **extra: object) -> str:
    from abt.log import JsonLineFormatter

    record = logging.LogRecord("abt.test", logging.INFO, __file__, 1, "%s", (msg,), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return RedactingFormatter(JsonLineFormatter()).format(record)


@pytest.mark.parametrize(
    "text",
    [
        '{"password": "correct horse battery"}',
        '{"password": "hunter 2 hunter"}',
        '{\\"client_secret\\": \\"aaa bbb ccc ddd 1234\\"}',
        _cat('token="', "abcdefgh12345 cut off"),
    ],
)
def test_a_quoted_credential_with_spaces_is_masked_whole(text: str) -> None:
    out = redact_sensitive_text(text)
    assert "***" in out
    for word in ("horse", "battery", "hunter", "aaa", "ccc", "abcdefgh"):
        assert word not in out


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (_cat('{"accessToken": "', "ya29.a0AfH6SMBxyz", '"}'), "ya29"),
        (_cat("clientSecret=", "abcdEFGH12345678"), "abcdEFGH"),
        (_cat("NGROK_AUTHTOKEN=", "2abcDEFghi12345678"), "2abcDEF"),
        ('{"password": "ab\\"cdefghij1"}', "cdefghij1"),
        ("[(b'authorization', b'Basic dXNlcjpwYXNzd29yZDE=')]", "dXNlcjpw"),
        ("Authorization:\n  Basic dXNlcjpwYXNzd29yZDE=", "dXNlcjpw"),
    ],
)
def test_credential_shapes_beyond_plain_name_equals_value_are_masked(text: str, secret: str) -> None:
    assert secret not in redact_sensitive_text(text)


def test_a_long_run_of_short_separated_segments_is_not_quadratic() -> None:
    """A hex or byte dump in a log line must not stall the redaction pass (it took minutes at this size)."""
    import time

    text = "-".join(["abc"] * 50_000)
    start = time.perf_counter()
    redact_sensitive_text(text)
    assert time.perf_counter() - start < 2


def test_a_short_or_prose_quoted_value_is_left_alone() -> None:
    assert redact_sensitive_text('password: "short"') == 'password: "short"'
    assert redact_sensitive_text("Missing token: SLACK_BOT_TOKEN") == "Missing token: SLACK_BOT_TOKEN"


@pytest.mark.parametrize("kind", sorted(_JSON_SECRETS))
def test_json_log_line_stays_valid_json_and_masks_the_secret(kind: str) -> None:
    """Every pattern family, in the message, in a nested JSON string and in an extra field."""
    import json

    secret = _JSON_SECRETS[kind]
    text = _JSON_SHAPES[kind] % secret
    embedded_json = json.dumps({"detail": text, "quoted": f'"{text}"'})

    for line in (_json_line(text), _json_line(embedded_json), _json_line("x", extra_field={"nested": [text]})):
        parsed = json.loads(line)
        assert secret not in line
        assert "***" in json.dumps(parsed)


def test_json_log_message_with_double_quoted_aws_headers_is_masked() -> None:
    """The message is JSON-encoded first, so its quotes arrive escaped (``\\"``)."""
    import json

    headers = json.dumps({"X-Amz-Security-Token": _FAKE_SESSION_TOKEN, "Content-Type": "application/json"})

    line = _json_line(f"request headers {headers}")

    assert _FAKE_SESSION_TOKEN not in line
    assert "Content-Type" in json.loads(line)["msg"]


def test_json_log_extra_with_aws_header_key_keeps_the_key_and_stays_valid() -> None:
    import json

    line = _json_line("sent", headers={"X-Amz-Security-Token": _FAKE_SESSION_TOKEN})

    assert json.loads(line)["headers"] == {"X-Amz-Security-Token": "***"}


def test_redact_sensitive_text_masks_pem_block() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAx... secret body ...\n-----END RSA PRIVATE KEY-----"
    masked = redact_sensitive_text(f"key={pem}")
    assert "secret body" not in masked
    assert "***" in masked


@pytest.mark.parametrize(
    "safe_prose",
    [
        "Compiled manifest for agent summarizer",
        "Wrote run_results.json to /tmp/ws/target",
        "https://example.com/path?query=1",
        "error: file not found /home/user/project/abt.yaml",
        "The quick brown fox jumps over the lazy dog",
    ],
)
def test_redact_sensitive_text_preserves_ordinary_prose(safe_prose: str) -> None:
    assert redact_sensitive_text(safe_prose) == safe_prose


def test_redact_sensitive_text_handles_empty_and_non_string() -> None:
    assert redact_sensitive_text("") == ""
    assert redact_sensitive_text(123) == "123"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "context",
    [
        "GH_TOKEN=gho_{secret}",
        "GH_TOKEN={secret}",
        "value=_gho_{secret}",
        '{"github": "gho_{secret}"}',
        "prefix_gho_{secret}_suffix",
    ],
)
def test_redact_sensitive_text_non_word_boundary_edges(context: str) -> None:
    """Tokens adjacent to ``_`` / ``=`` / quotes must still be masked.

    Regression guard: ``\\b`` treats ``_`` as a word char, so a leaked
    ``_gho_…`` (prefixed by underscore) was slipping through. The new patterns
    use ``(?<![A-Za-z0-9])`` so only alphanumerics block the match.
    """
    token_body = _cat("FdiaXLJyZxOHDo2Qeq", "7chs7zKkR38D3MhXRh")  # real-shape: 36 alphanum
    secret = "gho_" + token_body
    # Two of the parametrized cases embed the full token by replacing {secret}
    # with the body alone (not the prefix), so build both variants.
    rendered = context.replace("{secret}", token_body if "gho_{secret}" in context else secret)
    masked = redact_sensitive_text(rendered)
    assert token_body not in masked, f"leaked: {masked!r}"


# ---------------------------------------------------------------------------
# redact_payload — combined key + string-value pass
# ---------------------------------------------------------------------------


def test_redact_payload_masks_key_and_embedded_token() -> None:
    payload = {
        "agent_name": "summarizer",
        "api_token": "ghp_" + "a" * 36,
        "text": "leaked ghp_" + "b" * 36 + " in response",
        "nested": {
            "final_output": "visit with Bearer aaaaaaaaaaaaaaaaaa for auth",
            "safe": 1,
        },
    }
    out = redact_payload(payload)
    assert out["agent_name"] == "summarizer"
    assert out["api_token"] == "***"
    assert "ghp_" not in out["text"]
    # The Bearer pattern spans the label + token; both get masked (belt-and-suspenders).
    assert "aaaaaaaaaaaaaaaaaa" not in out["nested"]["final_output"]
    assert "***" in out["nested"]["final_output"]
    assert out["nested"]["safe"] == 1


def test_redact_payload_recurses_lists() -> None:
    out = redact_payload([{"text": "ghp_" + "c" * 36}, "sk-" + "d" * 40])
    assert "***" in out[0]["text"]
    assert "***" in out[1]


# ---------------------------------------------------------------------------
# RedactingLogFilter — attached to workspace/logs/abt.log
# ---------------------------------------------------------------------------


def test_redacting_formatter_redacts_message_and_traceback() -> None:
    formatter = RedactingFormatter(logging.Formatter("%(message)s"))
    secret = "ghp_" + "a" * 36
    try:
        raise RuntimeError(f"auth failed with {secret}")
    except RuntimeError:
        record = logging.LogRecord("abt.t", logging.ERROR, __file__, 1, "Bearer %s", ("b" * 40,), sys.exc_info())
    record.stack_info = f"stack mentions {secret}"

    out = formatter.format(record)

    assert secret not in out and "b" * 40 not in out
    assert "RuntimeError: auth failed with ***" in out
    assert formatter.format(logging.LogRecord("abt.t", logging.INFO, __file__, 1, "plain", None, None)) == "plain"


# ---------------------------------------------------------------------------
# abt.cli._ui — facade integration
# ---------------------------------------------------------------------------


def test_ui_facade_redacts_info_error_warn_plain() -> None:
    runner = CliRunner()
    secret = "ghp_" + "e" * 36

    import click

    @click.command()
    def _cmd() -> None:
        info(f"info {secret}")
        warn(f"warn {secret}")
        error(f"error {secret}")
        plain(f"plain {secret}")

    result = runner.invoke(_cmd, [])
    assert result.exit_code == 0
    assert secret not in result.output
    assert "***" in result.output


# ---------------------------------------------------------------------------
# artifact_writer — run_results.json / dag_summary.json / conversation snapshot
# ---------------------------------------------------------------------------


def _make_result_with_secret(secret: str) -> RunResult:
    return RunResult(
        ok=True,
        text=f"response leaking {secret}",
        agent_name="summarizer",
        input_tokens=1,
        output_tokens=2,
        elapsed_seconds=0.01,
    )


def test_run_results_json_is_redacted(tmp_path: Path) -> None:
    secret = "ghp_" + "f" * 36
    result = _make_result_with_secret(secret)
    write_run_results_artifact(tmp_path, "summarizer", result, started_at=0.0, run_id="run_x")
    payload = json.loads((tmp_path / "run_results.json").read_text())
    assert secret not in json.dumps(payload)
    assert "***" in payload["result"]["text"]


def test_dag_summary_json_is_redacted(tmp_path: Path) -> None:
    """Free-form fields in dag_summary shouldn't smuggle leaked tokens."""
    secret = _cat("xoxb-", "1234567890-ABCDEFGH")
    result = RunResult(
        ok=True,
        text="ok",
        agent_name=f"agent-{secret}",
        input_tokens=1,
        output_tokens=2,
        elapsed_seconds=0.01,
    )
    write_dag_summary_json(tmp_path, run_id="run_y", head_agent=f"agent-{secret}", result=result)
    content = (tmp_path / "dag_summary.json").read_text()
    assert secret not in content


def test_conversation_artifact_is_redacted(tmp_path: Path) -> None:
    secret = "sk-ant-api03-" + "g" * 40
    workspace = tmp_path
    result = _make_result_with_secret(secret)
    write_conversation_artifact(
        workspace_dir=workspace,
        run_id="run_z",
        agent_name="summarizer",
        prompt=f"please handle {secret}",
        result=result,
        started_at=0.0,
        model_id="stub",
    )
    out = workspace / "target" / "conversations" / "run_z" / "summarizer.json"
    payload = json.loads(out.read_text())
    assert secret not in json.dumps(payload)
    assert "***" in payload["prompt"]
    assert "***" in payload["output"]


@pytest.mark.parametrize("json_logs", [False, True])
def test_console_handlers_redact_secrets(
    json_logs: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Console (plain and JSON) handlers redact messages and ``logger.exception`` tracebacks."""
    from abt.infra.cli_logging import configure_cli_logging

    if json_logs:
        monkeypatch.setenv("ABT_JSON_LOGGING", "1")
    else:
        monkeypatch.delenv("ABT_JSON_LOGGING", raising=False)
    configure_cli_logging(debug=False, final_response=False, console_level=logging.INFO)
    secret = "xoxb-" + "1" * 20
    try:
        assert all(isinstance(h.formatter, RedactingFormatter) for h in logging.getLogger().handlers)
        logging.getLogger("abt.test").warning("token %s", "Bearer abcdefghijklmnop1234")
        try:
            raise ConnectionError(f"slack rejected {secret}")
        except ConnectionError:
            logging.getLogger("abt.test").exception("post failed")
        err = capsys.readouterr().err
        assert "abcdefghijklmnop1234" not in err
        assert secret not in err
        assert "ConnectionError" in err and "post failed" in err
    finally:
        logging.basicConfig(force=True)


def test_file_log_capture_redacts_exception_tracebacks(tmp_path: Path) -> None:
    from abt.infra.cli_logging import cli_file_log_capture

    secret = "sk-ant-" + "z" * 30
    with cli_file_log_capture(tmp_path, abt_logger_only=True):
        try:
            raise RuntimeError(f"provider said {secret}")
        except RuntimeError:
            logging.getLogger("abt.test").exception("call failed")
    text = (tmp_path / "logs" / "abt.log").read_text()
    assert "call failed" in text and "RuntimeError" in text
    assert secret not in text


@pytest.mark.parametrize(
    "template",
    [
        "http.https://github.com/.extraheader=Authorization: Basic {b64}",
        "http.https://github.com/.extraheader=Authorization: Bearer {token}",
        "http.https://github.com/.extraheader=PRIVATE-TOKEN: {token}",
        "http.extraheader=X-Api-Auth: {token}",
    ],
)
def test_git_extraheader_value_is_masked(template: str) -> None:
    # Generated per run: no secret-shaped literal sits in the source for scanners to flag.
    token = secrets.token_hex(12)
    b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    line = template.format(token=token, b64=b64)

    out = redact_sensitive_text(f"core.filemode=true\n{line}\ncore.bare=false")

    assert "extraheader=***" in out
    assert out.startswith("core.filemode=true\n") and out.endswith("\ncore.bare=false")
    assert token not in out
    assert b64 not in out
