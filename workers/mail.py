"""Email: one interface, three transports, set up by environment variables only.

    MAIL_TRANSPORT   log | smtp | resend. Unset: `log` in development; in
                     production, email alerts are off until it is set.
    MAIL_FROM        who alerts come from, "Parallx <alerts@example.com>"
                     (smtp and resend)
    MAIL_REPLY_TO    optional

    smtp     SMTP_HOST, SMTP_PORT (587; 465 with ssl), SMTP_USERNAME,
             SMTP_PASSWORD, SMTP_SECURITY = starttls (default) | ssl | none
    resend   RESEND_API_KEY

`log` is for development: each email is written to the worker's log — its
headers and its text — and nothing is sent. Production refuses it.

A transport says what became of a send, as a `parallx_db.alerts.Outcome`:
`sent`; `retry` when it certainly did not go (no connection, a rate limit, a
refused key); `failed` when trying again won't help (an address refused);
`unknown` when it may have gone (the connection broke after the message was
handed over). `idempotent` says whether a second send under the same key
sends nothing — true of Resend, for 24 hours, by its Idempotency-Key header —
which is what lets an `unknown` be tried again without sending twice.
"""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, parseaddr
from typing import Optional, Protocol

from parallx_db.alerts import Outcome

log = logging.getLogger("parallx.mail")


class MailConfigError(ValueError):
    """The MAIL_* / SMTP_* / RESEND_* settings don't add up; says which."""


@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    text: str
    html: str
    #: the idempotency key, and the Message-ID's local part
    key: str
    headers: dict = field(default_factory=dict)


class Transport(Protocol):
    name: str
    idempotent: bool

    def send(self, m: Message) -> Outcome: ...


class LogTransport:
    """Development: the email, written to the log."""
    name = "log"
    idempotent = False

    def send(self, m: Message) -> Outcome:
        headers = "".join(f"{k}: {v}\n" for k, v in m.headers.items())
        log.info("email %s (not sent: MAIL_TRANSPORT=log)\nTo: %s\nSubject: %s\n%s\n%s",
                 m.key, m.to, m.subject, headers, m.text)
        return Outcome("sent", provider_id=f"log:{m.key}")


class SmtpTransport:
    name = "smtp"
    idempotent = False

    def __init__(self, host: str, port: int, *, username: Optional[str],
                 password: Optional[str], security: str, sender: str,
                 reply_to: Optional[str] = None, timeout: float = 30) -> None:
        self.host, self.port, self.username, self.password = host, port, username, password
        self.security, self.sender, self.reply_to, self.timeout = (
            security, sender, reply_to, timeout)

    def build(self, m: Message) -> EmailMessage:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, m.to, m.subject
        if self.reply_to:
            msg["Reply-To"] = self.reply_to
        msg["Date"] = formatdate(usegmt=True)
        domain = parseaddr(self.sender)[1].rpartition("@")[2] or "localhost"
        msg["Message-ID"] = f"<{m.key}@{domain}>"
        for k, v in m.headers.items():
            msg[k] = v
        msg.set_content(m.text)
        msg.add_alternative(m.html, subtype="html")
        return msg

    def send(self, m: Message) -> Outcome:
        msg = self.build(m)
        cls = smtplib.SMTP_SSL if self.security == "ssl" else smtplib.SMTP
        try:
            smtp = cls(self.host, self.port, timeout=self.timeout)
        except (OSError, smtplib.SMTPException) as exc:
            return Outcome("retry", error=f"could not connect to {self.host}:{self.port}: {exc}")
        try:
            try:
                if self.security == "starttls":
                    smtp.starttls(context=ssl.create_default_context())
                if self.username:
                    smtp.login(self.username, self.password or "")
            except (OSError, smtplib.SMTPException) as exc:
                return Outcome("retry", error=f"SMTP session refused before sending: {exc}")
            try:
                refused = smtp.send_message(msg)
            except smtplib.SMTPRecipientsRefused as exc:
                return Outcome("failed", error=f"recipient refused: {exc.recipients}")
            except smtplib.SMTPSenderRefused as exc:
                return Outcome("retry", error=f"sender refused: {exc.smtp_code} {exc.smtp_error!r}")
            except smtplib.SMTPDataError as exc:
                # refused, not lost: a 4xx is worth another try, a 5xx is not
                return Outcome("retry" if 400 <= exc.smtp_code < 500 else "failed",
                               error=f"message refused: {exc.smtp_code} {exc.smtp_error!r}")
            except (OSError, smtplib.SMTPException) as exc:
                return Outcome("unknown", error=f"the connection broke while sending: {exc}")
            if refused:
                return Outcome("failed", error=f"recipient refused: {refused}")
            return Outcome("sent", provider_id=msg["Message-ID"])
        finally:
            try:
                smtp.quit()
            except Exception:
                pass


class ResendTransport:
    """Resend's API (https://resend.com/docs/api-reference/emails/send-email),
    with the email's key as the Idempotency-Key, and paced under Resend's
    default limit of two requests a second."""
    name = "resend"
    idempotent = True
    URL = "https://api.resend.com/emails"

    def __init__(self, api_key: str, *, sender: str, reply_to: Optional[str] = None,
                 post=None, min_interval: float = 0.6) -> None:
        self.api_key, self.sender, self.reply_to = api_key, sender, reply_to
        self.post, self.min_interval = post, min_interval
        self._lock, self._last = threading.Lock(), 0.0

    def _pace(self) -> None:
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def send(self, m: Message) -> Outcome:
        import httpx
        body = {"from": self.sender, "to": [m.to], "subject": m.subject,
                "html": m.html, "text": m.text}
        if m.headers:
            body["headers"] = dict(m.headers)
        if self.reply_to:
            body["reply_to"] = self.reply_to
        self._pace()
        try:
            r = (self.post or httpx.post)(
                self.URL, json=body, timeout=20,
                headers={"Authorization": f"Bearer {self.api_key}",
                         "Idempotency-Key": m.key, "User-Agent": "parallx-alerts"})
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return Outcome("retry", error=f"could not reach Resend: {exc}")
        except httpx.HTTPError as exc:
            return Outcome("unknown", error=f"no answer from Resend: {exc}")
        if 200 <= r.status_code < 300:
            try:
                rid = r.json().get("id")
            except ValueError:
                rid = None
            return Outcome("sent", provider_id=rid)
        try:
            err = r.json()
        except ValueError:
            err = {}
        why = f"Resend {r.status_code} {err.get('name', '')}: {err.get('message', r.text[:200])}"
        if r.status_code == 429:
            return Outcome("retry", error=why)
        if r.status_code == 409 or r.status_code >= 500:
            # 409: this key reached Resend before (it may have sent), or is
            # being sent now; 5xx: it may have been accepted
            return Outcome("unknown", error=why)
        if r.status_code in (401, 403):
            return Outcome("retry", error=why)       # the key or the domain: fixable
        return Outcome("failed", error=why)


def from_env(env: Mapping[str, str] = os.environ) -> Optional[Transport]:
    """The transport the environment configures; None when email is off (in
    production, MAIL_TRANSPORT unset). Raises MailConfigError, naming the
    setting, when the configuration is incomplete."""
    production = env.get("APP_ENV", "development") == "production"
    kind = env.get("MAIL_TRANSPORT", "").strip().lower()
    if not kind:
        return None if production else LogTransport()
    if kind == "log":
        if production:
            raise MailConfigError("MAIL_TRANSPORT=log only writes email to the log; "
                                  "production needs smtp or resend")
        return LogTransport()
    if kind not in ("smtp", "resend"):
        raise MailConfigError(f"MAIL_TRANSPORT={kind}: use log, smtp or resend")
    sender = env.get("MAIL_FROM", "").strip()
    if not sender or "@" not in parseaddr(sender)[1]:
        raise MailConfigError(f"MAIL_TRANSPORT={kind} needs MAIL_FROM, the address "
                              "alerts come from, like 'Parallx <alerts@example.com>'")
    reply_to = env.get("MAIL_REPLY_TO", "").strip() or None
    if kind == "resend":
        key = env.get("RESEND_API_KEY", "").strip()
        if not key:
            raise MailConfigError("MAIL_TRANSPORT=resend needs RESEND_API_KEY")
        return ResendTransport(key, sender=sender, reply_to=reply_to)
    host = env.get("SMTP_HOST", "").strip()
    if not host:
        raise MailConfigError("MAIL_TRANSPORT=smtp needs SMTP_HOST")
    security = env.get("SMTP_SECURITY", "").strip().lower() or (
        "ssl" if env.get("SMTP_PORT", "").strip() == "465" else "starttls")
    if security not in ("starttls", "ssl", "none"):
        raise MailConfigError(f"SMTP_SECURITY={security}: use starttls, ssl or none")
    try:
        port = int(env.get("SMTP_PORT", "").strip() or (465 if security == "ssl" else 587))
    except ValueError:
        raise MailConfigError("SMTP_PORT must be a number") from None
    return SmtpTransport(host, port, username=env.get("SMTP_USERNAME", "").strip() or None,
                         password=env.get("SMTP_PASSWORD") or None, security=security,
                         sender=sender, reply_to=reply_to)


def problems(env: Mapping[str, str] = os.environ) -> list[str]:
    """What stops email alerts, as sentences; empty when they can go."""
    try:
        transport = from_env(env)
    except MailConfigError as exc:
        return [f"email alerts are off: {exc}"]
    if transport is None:
        return ["email alerts are off until MAIL_TRANSPORT (smtp or resend) and MAIL_FROM "
                "are set; the in-app list of new filings works without them"]
    if env.get("APP_ENV", "development") == "production" and \
            not env.get("APP_URL", "").startswith("https://"):
        return ["email alerts are off: APP_URL must be the app's https:// address, "
                "which every alert links to"]
    return []
