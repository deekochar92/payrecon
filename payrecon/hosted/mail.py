"""Transactional email (Linear LEA-74). Provider-agnostic: any SMTP relay, configured by two environment
variables, so the owner's part is an account at an EU provider (Postmark, Scaleway TEM, Mailgun EU) and a
sending domain; the credentials go into the Render environment, never into the repo.

    PAYRECON_SMTP_URL   smtp://user:password@host:587   (STARTTLS)  or  smtps://user:password@host:465 (TLS)
    PAYRECON_MAIL_FROM  "payrecon <no-reply@example.com>"
    PAYRECON_PUBLIC_URL https://app.example.com        (links in emails; falls back to the request's host)

Unconfigured servers keep working: the message is kept in an in-memory outbox (shown to the user as "email
is not set up on this server" where it matters), so sign-up, reset and invitations can be tested end to end.
Plain text only; nothing from a tenant's files is ever put in an email, only links and counts.
"""
from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import unquote, urlsplit


class Mailer:
    def __init__(self, smtp_url: str | None = None, sender: str | None = None, transport=None):
        self.url = smtp_url if smtp_url is not None else os.environ.get("PAYRECON_SMTP_URL", "")
        self.sender = sender or os.environ.get("PAYRECON_MAIL_FROM", "payrecon <no-reply@localhost>")
        self.transport = transport                   # tests: callable(EmailMessage)
        self.outbox: list[EmailMessage] = []          # unconfigured servers and tests

    @property
    def configured(self) -> bool:
        return bool(self.url) or self.transport is not None

    def send(self, to: str, subject: str, text: str) -> bool:
        """Returns True when handed to a relay (or a test transport); False when only kept in the outbox."""
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, to, subject
        msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid(domain="payrecon")
        msg["Auto-Submitted"] = "auto-generated"
        msg.set_content(text)
        if self.transport is not None:
            self.transport(msg)
            return True
        if not self.url:
            self.outbox.append(msg)
            return False
        self._smtp(msg)
        return True

    def _smtp(self, msg: EmailMessage) -> None:
        u = urlsplit(self.url)
        host, port = u.hostname or "localhost", u.port or (465 if u.scheme == "smtps" else 587)
        user, pw = unquote(u.username or ""), unquote(u.password or "")
        ctx = ssl.create_default_context()
        if u.scheme == "smtps":
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls(context=ctx)
        with server:
            if user:
                server.login(user, pw)
            server.send_message(msg)


def public_url(request=None) -> str:
    """Base URL for links in emails: PAYRECON_PUBLIC_URL, else the request's forwarded host."""
    env = os.environ.get("PAYRECON_PUBLIC_URL", "").rstrip("/")
    if env:
        return env
    if request is None:
        return "http://localhost:8000"
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


# ---------------------------------------------------------------- the messages
def reset_text(link: str, hours: int) -> str:
    return (f"Someone asked to reset the password of this payrecon account.\n\n"
            f"Set a new password here (valid {hours} hours):\n{link}\n\n"
            f"If that was not you, ignore this email; the password stays as it is.\n")


def invite_text(company: str, by: str, link: str, days: int) -> str:
    return (f"{by} invited you to the payrecon workspace of {company}.\n\n"
            f"Accept and choose a password here (valid {days} days):\n{link}\n\n"
            f"payrecon reconciles PSP payouts (Stripe, Mollie, Adyen) against the bank and the ledger, "
            f"to the cent, every month.\n")


def alerts_text(company: str, items: list[str], link: str) -> str:
    lines = "\n".join(f"- {m}" for m in items)
    return (f"payrecon raised {len(items)} new alert(s) for {company}:\n\n{lines}\n\n"
            f"Open the workspace: {link}\n")
