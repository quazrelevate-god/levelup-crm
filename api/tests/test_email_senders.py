"""Which sender the configuration picks, and what Resend is sent (docs/29).

This exists because of a failure that was misdiagnosed twice. On Railway,
`smtplib` cannot open a socket to `smtp.gmail.com:587` at all — the platform
blocks outbound SMTP ports to keep its address ranges off spam blocklists, and
the error is `OSError: [Errno 101] Network is unreachable` **before any login
is attempted**. That looks exactly like a wrong password, and twice it was
treated as one. Hence an HTTPS sender, and hence a test that pins which sender
a given configuration produces.

These are unit tests with a stubbed transport: nothing here reaches Resend,
and no test can reach a real address.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.services.email import (
    Attachment,
    Outgoing,
    RecordingEmailSender,
    ResendEmailSender,
    SmtpEmailSender,
    build_sender,
)

_MESSAGE = Outgoing(
    to=("someone@example.com",),
    subject="Your code to finish creating your workspace",
    body="Your confirmation code is:\n\n    123456\n",
)


def _settings(**overrides: Any) -> Settings:
    base = Settings(_env_file=None)  # type: ignore[call-arg]
    return base.model_copy(update=overrides)


def _capture(sent: list[httpx.Request], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json={"id": "re_123"})

    return httpx.MockTransport(handler)


# --- which sender ------------------------------------------------------------


def test_nothing_configured_sends_nothing() -> None:
    """The deliberate default. A developer with production-shaped data must
    not be able to mail a real customer from a laptop."""
    assert isinstance(build_sender(_settings()), RecordingEmailSender)


def test_smtp_host_alone_still_uses_smtp() -> None:
    """Self-hosting, and anywhere port 587 is actually open, is unchanged."""
    sender = build_sender(_settings(smtp_host="smtp.example.com"))
    assert isinstance(sender, SmtpEmailSender)


def test_a_resend_key_wins_over_smtp() -> None:
    """When both are set, SMTP is the one that was tried and did not work.

    Preferring it would silently keep the broken path on exactly the
    deployment that configured its way out of it.
    """
    sender = build_sender(_settings(smtp_host="smtp.gmail.com", resend_api_key="re_test"))
    assert isinstance(sender, ResendEmailSender)


# --- what gets sent ----------------------------------------------------------


async def test_the_message_is_posted_as_plain_text() -> None:
    sent: list[httpx.Request] = []
    sender = ResendEmailSender(
        _settings(resend_api_key="re_test", smtp_from_address="crm@example.com"),
        transport=_capture(sent),
    )

    await sender.send(_MESSAGE)

    assert len(sent) == 1
    payload = json.loads(sent[0].content)
    assert payload["from"] == "crm@example.com"
    assert payload["to"] == ["someone@example.com"]
    assert payload["subject"] == _MESSAGE.subject
    assert payload["text"] == _MESSAGE.body
    # No HTML body: every message this product sends is plain text, and an
    # HTML one is another place a set-password link can be rewritten.
    assert "html" not in payload


async def test_the_key_travels_in_the_header_not_the_body() -> None:
    """So a logged payload — and the error text this sender raises — never
    carries the credential."""
    sent: list[httpx.Request] = []
    sender = ResendEmailSender(_settings(resend_api_key="re_secret"), transport=_capture(sent))

    await sender.send(_MESSAGE)

    assert sent[0].headers["authorization"] == "Bearer re_secret"
    assert "re_secret" not in sent[0].content.decode()


async def test_attachments_are_base64_encoded() -> None:
    """Scheduled reports send a CSV, so this is not hypothetical."""
    sent: list[httpx.Request] = []
    sender = ResendEmailSender(_settings(resend_api_key="re_test"), transport=_capture(sent))

    await sender.send(
        Outgoing(
            to=("someone@example.com",),
            subject="Report",
            body="Attached.",
            attachments=(Attachment(filename="leads.csv", content=b"a,b\n1,2\n"),),
        )
    )

    attachment = json.loads(sent[0].content)["attachments"][0]
    assert attachment["filename"] == "leads.csv"
    assert base64.b64decode(attachment["content"]) == b"a,b\n1,2\n"
    assert attachment["content_type"] == "text/csv"


async def test_a_rejection_raises_rather_than_passing_silently() -> None:
    """The callers that matter catch and log. Swallowing it here as well
    would mean a send could fail silently somewhere that wanted to know —
    and an unverified sending domain is the most likely rejection of all.
    """
    sender = ResendEmailSender(
        _settings(resend_api_key="re_test"),
        transport=_capture([], status=403),
    )

    with pytest.raises(RuntimeError, match="resend rejected"):
        await sender.send(_MESSAGE)


async def test_the_rejection_message_carries_no_key() -> None:
    sender = ResendEmailSender(
        _settings(resend_api_key="re_secret"),
        transport=_capture([], status=422),
    )

    with pytest.raises(RuntimeError) as caught:
        await sender.send(_MESSAGE)
    assert "re_secret" not in str(caught.value)
