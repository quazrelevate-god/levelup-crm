"""Outbound email (M8).

Three senders, and which one you get is decided by configuration alone:

- **`ResendEmailSender`** when `RESEND_API_KEY` is set. HTTPS, not SMTP, which
  is the only thing that works on a managed platform: Railway blocks outbound
  SMTP ports to keep its address ranges off spam lists, so `smtplib` there
  fails with `Errno 101 Network is unreachable` before any login is attempted.
  That failure looks exactly like a wrong password and is not one.
- **`SmtpEmailSender`** when `SMTP_HOST` is set. Still right for self-hosting,
  and for anywhere port 587 is actually open.
- **`RecordingEmailSender`** otherwise, which is the deliberate default:
  **with nothing configured, nothing is sent.**

That is not a placeholder. A developer running the stack locally has a copy of
production-shaped data often enough that "the scheduler mailed a real customer
from my laptop" is a plausible accident, and a test suite that quietly required
a live SMTP server would be worse than one that has none. `RecordingEmailSender`
keeps what it would have sent, so local work and tests can assert on it.
"""

from __future__ import annotations

import base64
import logging
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Protocol

import httpx

from app.config import Settings

__all__ = [
    "Attachment",
    "EmailSender",
    "Outgoing",
    "RecordingEmailSender",
    "ResendEmailSender",
    "SmtpEmailSender",
    "build_sender",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Attachment:
    filename: str
    content: bytes
    media_type: str = "text/csv"


@dataclass(frozen=True, slots=True)
class Outgoing:
    to: tuple[str, ...]
    subject: str
    body: str
    attachments: tuple[Attachment, ...] = ()


class EmailSender(Protocol):
    """The seam. Deliberately one method — M8 needs no more."""

    async def send(self, message: Outgoing) -> None: ...


@dataclass
class RecordingEmailSender:
    """Records instead of sending. The default when no host is configured."""

    sent: list[Outgoing] = field(default_factory=list)

    async def send(self, message: Outgoing) -> None:
        self.sent.append(message)
        logger.info(
            "email.suppressed",
            extra={
                "recipients": len(message.to),
                "subject": message.subject,
                "attachments": len(message.attachments),
            },
        )


class SmtpEmailSender:
    """Real delivery.

    `smtplib` is synchronous and this runs inside an async worker, so the send
    is pushed to a thread. A scheduler tick that blocked the event loop for the
    length of an SMTP handshake would stall every other schedule behind it.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def send(self, message: Outgoing) -> None:
        import anyio

        await anyio.to_thread.run_sync(self._send_blocking, message)

    def _send_blocking(self, message: Outgoing) -> None:
        settings = self._settings
        assert settings.smtp_host is not None

        mail = EmailMessage()
        mail["From"] = settings.smtp_from_address
        mail["To"] = ", ".join(message.to)
        mail["Subject"] = message.subject
        mail.set_content(message.body)

        for attachment in message.attachments:
            maintype, _, subtype = attachment.media_type.partition("/")
            mail.add_attachment(
                attachment.content,
                maintype=maintype or "application",
                subtype=subtype or "octet-stream",
                filename=attachment.filename,
            )

        with smtplib.SMTP(
            settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds
        ) as client:
            if settings.smtp_use_tls:
                client.starttls()
            if settings.smtp_username and settings.smtp_password:
                client.login(settings.smtp_username, settings.smtp_password)
            client.send_message(mail)


_RESEND_URL = "https://api.resend.com/emails"
_RESEND_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


@dataclass
class ResendEmailSender:
    """Send over HTTPS instead of SMTP.

    Not a preference. A managed platform blocks outbound SMTP ports — Railway
    does, to keep its address ranges off spam blocklists — so `smtplib` there
    cannot open the socket at all, whatever the credentials are. Port 443 is
    open, because that is how everything else reaches its APIs.

    **Raises on failure rather than swallowing it.** The two callers that
    matter already wrap sends in a try/except and log, because a signup that
    500s over a briefly-unreachable mail server is a signup whose row exists
    and whose owner was told it did not. Deciding that here as well would mean
    a send could fail silently in a context that wanted to know.
    """

    settings: Settings
    transport: httpx.AsyncBaseTransport | None = None

    async def send(self, message: Outgoing) -> None:
        key = self.settings.resend_api_key
        assert key is not None  # build_sender only returns this when it is set

        payload: dict[str, Any] = {
            "from": self.settings.smtp_from_address,
            "to": list(message.to),
            "subject": message.subject,
            # Plain text only. Every message this product sends is plain text,
            # and an HTML body would be one more place for a set-password link
            # to be rewritten by something in the middle.
            "text": message.body,
        }
        if message.attachments:
            payload["attachments"] = [
                {
                    "filename": attachment.filename,
                    "content": base64.b64encode(attachment.content).decode("ascii"),
                    "content_type": attachment.media_type,
                }
                for attachment in message.attachments
            ]

        async with httpx.AsyncClient(timeout=_RESEND_TIMEOUT, transport=self.transport) as client:
            response = await client.post(
                _RESEND_URL,
                json=payload,
                headers={"Authorization": f"Bearer {key}"},
            )

        if response.status_code >= 300:
            # The body carries Resend's own reason — an unverified sending
            # domain, most often — and that is the one thing worth having in
            # the log. Truncated, and never the key, which is in the header.
            raise RuntimeError(
                f"resend rejected the message: {response.status_code} {response.text[:200]}"
            )


def build_sender(settings: Settings) -> EmailSender:
    """Whichever sender the configuration asks for.

    Resend first: when both are set, the deployment is on a platform where
    SMTP was tried and did not work, and silently preferring the broken one
    would be the worst of the three outcomes.
    """
    if settings.resend_api_key:
        return ResendEmailSender(settings)
    if settings.smtp_host:
        return SmtpEmailSender(settings)
    return RecordingEmailSender()
