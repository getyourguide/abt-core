from __future__ import annotations

import asyncio
import smtplib
import ssl
from typing import Any

import pytest

from abt.context import VarCallable
from abt.contracts.types import RunResult, RunStop
from abt.exposures import ExposureResource
from abt.exposures.dispatcher import PARTIAL_ANSWER_NOTE, build_ad_hoc_exposure, dispatch_exposure, label_partial_answer
from abt.io_models import IoFreshness
from abt.profiles import ProfileTarget


class _FakeSMTP:
    instances: list[_FakeSMTP] = []

    def __init__(
        self, host: str, port: int, timeout: float | None = None, context: ssl.SSLContext | None = None
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.started_tls = False
        self.login_call: tuple[str, str] | None = None
        self.sent: list[dict[str, Any]] = []
        _FakeSMTP.instances.append(self)

    def starttls(self, context: ssl.SSLContext | None = None) -> None:
        self.started_tls = True
        self.context = context

    def login(self, username: str, password: str) -> None:
        self.login_call = (username, password)

    def send_message(self, msg, to_addrs: list[str]) -> None:
        self.sent.append({"msg": msg, "to_addrs": to_addrs})

    def __enter__(self) -> _FakeSMTP:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_fake_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeSMTP.instances = []
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTP)


def _creds(**overrides: str) -> dict[str, str]:
    base = {"host": "smtp.example.com", "from_address": "bot@example.com"}
    base.update(overrides)
    return base


def _profile_with_email_creds(**overrides: str) -> ProfileTarget:
    return ProfileTarget(
        type="openai",
        model_id="gpt-4.1-mini",
        credentials={"email": _creds(**overrides)},
    )


def _profile_no_email_creds() -> ProfileTarget:
    return ProfileTarget(type="openai", model_id="gpt-4.1-mini", credentials={})


# ---------------------------------------------------------------------------
# Ad-hoc exposure parsing
# ---------------------------------------------------------------------------


def test_build_ad_hoc_exposure_email_sets_to_and_email_ns() -> None:
    ex = build_ad_hoc_exposure("email:someone@example.com")
    assert ex.type == "email"
    assert ex.credentials_ns == "email"
    assert ex.config["to"] == "someone@example.com"


# ---------------------------------------------------------------------------
# Dispatcher unit tests
# ---------------------------------------------------------------------------


def test_email_dispatcher_sends_happy_path() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="hello world"),
        config={"to": "a@example.com", "subject": "hi"},
        credentials=_creds(username="bot", password="secret"),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.host == "smtp.example.com"
    assert smtp.port == 587
    assert smtp.started_tls is True
    assert smtp.login_call == ("bot", "secret")
    sent = smtp.sent[0]
    assert sent["to_addrs"] == ["a@example.com"]
    assert sent["msg"]["From"] == "bot@example.com"
    assert sent["msg"]["To"] == "a@example.com"
    assert sent["msg"]["Subject"] == "hi"
    assert sent["msg"].get_content().strip() == "hello world"


def test_email_dispatcher_splits_to_cc_bcc_and_excludes_bcc_from_headers() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="body"),
        config={"to": "a@example.com, b@example.com", "cc": "c@example.com", "bcc": "d@example.com"},
        credentials=_creds(),
    )
    smtp = _FakeSMTP.instances[-1]
    sent = smtp.sent[0]
    assert sent["to_addrs"] == ["a@example.com", "b@example.com", "c@example.com", "d@example.com"]
    assert sent["msg"]["To"] == "a@example.com, b@example.com"
    assert sent["msg"]["Cc"] == "c@example.com"
    assert "d@example.com" not in str(sent["msg"])


def test_email_dispatcher_accepts_list_of_addresses() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="body"),
        config={"to": ["a@example.com", "b@example.com"]},
        credentials=_creds(),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.sent[0]["to_addrs"] == ["a@example.com", "b@example.com"]


@pytest.mark.parametrize("ok,expected", [(True, "[abt] Agent run succeeded"), (False, "[abt] Agent run failed")])
def test_email_dispatcher_default_subject(ok: bool, expected: str) -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=ok, text="body"),
        config={"to": "a@example.com"},
        credentials=_creds(),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.sent[0]["msg"]["Subject"] == expected


def test_email_dispatcher_raises_when_host_missing() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="credentials.email.host"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials={"from_address": "bot@example.com"},
        )


def test_email_dispatcher_raises_when_from_address_missing() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="credentials.email.from_address"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials={"host": "smtp.example.com"},
        )


def test_email_dispatcher_raises_when_to_missing() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="config.to"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={},
            credentials=_creds(),
        )


def test_email_dispatcher_raises_when_username_set_without_password() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="password is empty"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials=_creds(username="bot"),
        )


def test_email_dispatcher_unauthenticated_relay_skips_login() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="body"),
        config={"to": "a@example.com"},
        credentials=_creds(),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.login_call is None


def test_email_dispatcher_refuses_login_without_tls() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="use_tls.*use_ssl"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials=_creds(username="bot", password="secret", use_tls="false"),
        )
    assert _FakeSMTP.instances == []


def test_email_dispatcher_refuses_login_with_explicit_false_flags() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="use_tls.*use_ssl"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials=_creds(username="bot", password="secret", use_ssl="false", use_tls="false"),
        )
    assert _FakeSMTP.instances == []


def test_email_dispatcher_raises_when_password_set_without_username() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="username is empty"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials=_creds(password="secret"),
        )
    assert _FakeSMTP.instances == []


def test_email_dispatcher_unauthenticated_plaintext_relay_allowed() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="body"),
        config={"to": "a@example.com"},
        credentials=_creds(use_tls="false"),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.started_tls is False
    assert smtp.login_call is None
    assert len(smtp.sent) == 1


def test_email_dispatcher_login_over_implicit_tls_allowed() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="body"),
        config={"to": "a@example.com"},
        credentials=_creds(username="bot", password="secret", use_ssl="true"),
    )
    assert _FakeSMTP.instances[-1].login_call == ("bot", "secret")


def test_email_dispatcher_raises_on_partial_recipient_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.adapters.email import email_dispatcher

    class _RefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs: list[str]) -> dict[str, Any]:
            super().send_message(msg, to_addrs=to_addrs)
            return {"bad@example.com": (550, b"No such user")}

    monkeypatch.setattr(smtplib, "SMTP", _RefusingSMTP)

    with pytest.raises(smtplib.SMTPRecipientsRefused):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com, bad@example.com"},
            credentials=_creds(),
        )


def test_email_dispatcher_use_ssl_defaults_port_465_and_skips_starttls() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="body"),
        config={"to": "a@example.com"},
        credentials=_creds(use_ssl="true"),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.port == 465
    assert smtp.started_tls is False


def test_email_dispatcher_raises_when_tls_and_ssl_both_true() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="mutually exclusive"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials=_creds(use_tls="true", use_ssl="true"),
        )


def test_email_dispatcher_raises_on_invalid_boolean() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="use_tls"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com"},
            credentials=_creds(use_tls="maybe"),
        )


def test_email_dispatcher_raises_on_invalid_content_type() -> None:
    from abt.adapters.email import email_dispatcher

    with pytest.raises(ValueError, match="content_type"):
        email_dispatcher(
            result=RunResult(ok=True, text="body"),
            config={"to": "a@example.com", "content_type": "markdown"},
            credentials=_creds(),
        )


def test_email_dispatcher_html_content_type() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="<b>hi</b>"),
        config={"to": "a@example.com", "content_type": "html"},
        credentials=_creds(),
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.sent[0]["msg"].get_content_type() == "text/html"


# ---------------------------------------------------------------------------
# Full workflow tests via dispatch_exposure
# ---------------------------------------------------------------------------


def test_dispatch_exposure_email_skips_when_credentials_missing() -> None:
    exposure = ExposureResource(
        unique_id="exposure.p.email",
        name="notify",
        type="email",
        credentials_ns="email",
        config={"to": "a@example.com"},
        freshness=IoFreshness(on_missing_credentials="skip"),
        source_path="exposures/notify.yaml",
    )
    result = RunResult(ok=True, text="workflow output")

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=result,
            profile=_profile_no_email_creds(),
            var_callable=VarCallable({}),
            providers_dir=None,
        )
    )
    assert not _FakeSMTP.instances


def test_dispatch_exposure_email_with_jinja_to() -> None:
    exposure = ExposureResource(
        unique_id="exposure.p.email",
        name="notify",
        type="email",
        credentials_ns="email",
        config={"to": "{{ var('recipient') }}"},
        source_path="exposures/notify.yaml",
    )
    result = RunResult(ok=True, text="jinja output")
    vc = VarCallable({"recipient": "a@example.com"})

    asyncio.run(
        dispatch_exposure(
            exposure,
            result=result,
            profile=_profile_with_email_creds(),
            var_callable=vc,
            providers_dir=None,
        )
    )
    smtp = _FakeSMTP.instances[-1]
    assert smtp.sent[0]["to_addrs"] == ["a@example.com"]


# ---------------------------------------------------------------------------
# Answers from a run a guard ended early
# ---------------------------------------------------------------------------


def test_label_partial_answer_marks_only_a_stopped_run_that_has_an_answer() -> None:
    stop = RunStop(kind="budget_exhausted")
    labelled = label_partial_answer(RunResult(ok=True, text="findings", stop=stop))
    assert labelled.text == f"findings\n\n{PARTIAL_ANSWER_NOTE}"
    assert labelled.stop == stop

    finished = RunResult(ok=True, text="findings")
    assert label_partial_answer(finished) is finished
    no_answer = RunResult(ok=False, text="", stop=stop)
    assert label_partial_answer(no_answer) is no_answer


def test_dispatch_exposure_tells_the_reader_when_the_answer_is_partial() -> None:
    exposure = ExposureResource(
        unique_id="exposure.p.email",
        name="notify",
        type="email",
        credentials_ns="email",
        config={"to": "a@example.com"},
        source_path="exposures/notify.yaml",
    )
    asyncio.run(
        dispatch_exposure(
            exposure,
            result=RunResult(ok=True, text="partial findings", stop=RunStop(kind="loop_detected")),
            profile=_profile_with_email_creds(),
            var_callable=VarCallable({}),
            providers_dir=None,
        )
    )
    body = _FakeSMTP.instances[-1].sent[0]["msg"].get_content()
    assert "partial findings" in body and PARTIAL_ANSWER_NOTE in body


def _assert_verifying(context: ssl.SSLContext | None) -> None:
    assert context is not None, "no SSL context: smtplib would not verify the server certificate"
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_email_dispatcher_starttls_verifies_the_server_certificate() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="x"), config={"to": "a@example.com"}, credentials=_creds(use_tls="true")
    )

    smtp = _FakeSMTP.instances[-1]
    assert smtp.started_tls is True
    _assert_verifying(smtp.context)


def test_email_dispatcher_implicit_tls_verifies_the_server_certificate() -> None:
    from abt.adapters.email import email_dispatcher

    email_dispatcher(
        result=RunResult(ok=True, text="x"), config={"to": "a@example.com"}, credentials=_creds(use_ssl="true")
    )

    _assert_verifying(_FakeSMTP.instances[-1].context)
