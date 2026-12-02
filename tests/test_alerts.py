"""Filing alerts by email: who hears of a filing, when, and only once.

    parallx_db.alerts    fan-out, composing, the send ledger, the in-app list
    workers/alerts.py    the words, and one round of delivery
    workers/mail.py      the transports: log, SMTP, Resend
    api/routers/alerts   settings, the list, a filing's page, unsubscribing

The people: Iix (`paid`) and IIx (`analyst`) subscribers, a `free` account, a
platform admin (`staff`), an Iix subscriber whose address was never verified,
and one (`elsewhere`) who researches Microsoft, not NVIDIA. Mail goes to a
transport that keeps what it is handed and answers as each test tells it.

Database tests skip unless TEST_DATABASE_URL is set.
"""
from __future__ import annotations

import logging
import os
import re
import smtplib
import unittest
from datetime import date, datetime, time, timedelta, timezone
from unittest import mock

from test_ingest_e2e import DSN
from test_sync import _Edgar

APP = "http://app.test"
#: Wednesday 9 December 2026, 4:30 p.m. in New York: after-hours
NOW = datetime(2026, 12, 9, 21, 30, tzinfo=timezone.utc)
#: the next 7:00 a.m. in New York, the default digest time
NEXT_DIGEST = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
A1, A2, A3 = "0001045810-26-000201", "0001045810-26-000202", "0001045810-26-000203"
B1 = "0000789019-26-000301"
NVDA_CIK, MSFT_CIK = "0001045810", "0000789019"

#: words an alert must never use: it says what was filed, never what to do
ADVICE = re.compile(r"\b(buy|sell|bullish|bearish|outperform|underperform|price target)\b",
                    re.I)


def item(**kw) -> dict:
    """A filing as `parallx_db.alerts.filing_item` states it."""
    out = {
        "accession": A1, "ticker": "NVDA", "company": "NVIDIA CORP", "cik": NVDA_CIK,
        "form_type": "8-K", "form_name": "current report", "about": "results of operations",
        "items": ["2.02", "9.01"], "report_date": None,
        "accepted_at": "2026-12-09T21:05:00+00:00",
        "accepted_label": "Wed 9 Dec 2026, 4:05 p.m. ET",
        "session": {"kind": "after_hours", "label": "After-hours (4:00–8:00 p.m. ET)",
                    "trade_date": "2026-12-09"},
        "url": f"{APP}/filings/{A1}",
        "edgar_url": "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000201/"
                     f"{A1}-index.htm",
        "changes": {"status": "not_compared", "items": [], "more": 0,
                    "note": "Parallx compares annual and quarterly reports with the previous "
                            "one of the same form. An 8-K reports an event, so there is "
                            "nothing to compare it with."},
    }
    out.update(kw)
    return out


LINKS = {"app": APP, "settings": f"{APP}/account#alerts",
         "unsubscribe": f"{APP}/unsubscribe?token=tok",
         "unsubscribe_post": f"{APP}/api/alerts/unsubscribe?token=tok"}

CHANGES = {"status": "changes", "more": 2, "note": None, "items": [
    {"kind": "newly_disclosed", "title": "H20 Newly Disclosed",
     "summary": "First mentioned in this 10-K.", "topic": "H20",
     "quote": "We are required to obtain a license for H20 <exports> to China.", "page": 31,
     "compared_with": "FY2025 10-K",
     "evidence_url": f"{APP}/evidence/7?cite=7%3Ap3&entity=h20"}]}


class Outbox:
    """A mail transport that keeps every message it is handed, and answers
    `answer(message, tries)`: "sent", "retry", "failed", "unknown", or an
    exception to raise."""

    def __init__(self, *, name: str = "fake", idempotent: bool = False, answer=None):
        self.name, self.idempotent = name, idempotent
        self.answer = answer or (lambda m, tries: "sent")
        self.attempts: list = []

    def send(self, m):
        from parallx_db.alerts import Outcome
        tries = 1 + sum(1 for a in self.attempts if a.key == m.key)
        self.attempts.append(m)
        a = self.answer(m, tries)
        if isinstance(a, BaseException):
            raise a
        if a == "sent":
            return Outcome("sent", provider_id=f"fake-{len(self.attempts)}")
        return Outcome(a, error=f"the fake said {a}")

    def to(self, who: str) -> list:
        return [m for m in self.attempts if m.to == f"{who}@example.com"]

    def keys(self) -> list[str]:
        return [m.key for m in self.attempts]


# ------------------------------------------------------------- no database


class Schedules(unittest.TestCase):
    def test_the_next_digest_is_strictly_after(self):
        from parallx_db.alerts import next_digest
        seven = time(7, 0)
        self.assertEqual(next_digest(NOW, seven, "America/New_York"), NEXT_DIGEST)
        self.assertEqual(next_digest(NEXT_DIGEST - timedelta(seconds=1), seven,
                                     "America/New_York"), NEXT_DIGEST)
        self.assertEqual(next_digest(NEXT_DIGEST, seven, "America/New_York"),
                         NEXT_DIGEST + timedelta(days=1))

    def test_the_previous_digest_is_at_or_before(self):
        from parallx_db.alerts import previous_digest
        seven = time(7, 0)
        self.assertEqual(previous_digest(NEXT_DIGEST, seven, "America/New_York"), NEXT_DIGEST)
        self.assertEqual(previous_digest(NOW, seven, "America/New_York"),
                         datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc))

    def test_a_digest_keeps_its_wall_clock_time_in_any_zone_and_season(self):
        from parallx_db.alerts import next_digest
        # 7:00 in New York is 12:00 UTC in winter and 11:00 UTC from 14 March 2027
        self.assertEqual(next_digest(datetime(2027, 3, 13, 13, tzinfo=timezone.utc), time(7),
                                     "America/New_York"),
                         datetime(2027, 3, 14, 11, tzinfo=timezone.utc))
        # 6:30 p.m. in Mumbai, UTC+5:30 all year
        self.assertEqual(next_digest(NOW, time(18, 30), "Asia/Kolkata"),
                         datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc))
        # a time the clocks skip still has a digest that day
        skipped = next_digest(datetime(2027, 3, 14, 5, tzinfo=timezone.utc), time(2, 30),
                              "America/New_York")
        self.assertEqual(skipped.date(), date(2027, 3, 14))

    def test_time_zones_are_iana_names(self):
        from parallx_db.alerts import valid_timezone
        self.assertTrue(valid_timezone("Asia/Kolkata"))
        self.assertFalse(valid_timezone("IST+5:30"))
        self.assertFalse(valid_timezone("Mars/Olympus_Mons"))


class Plans(unittest.TestCase):
    def test_iix_and_iix_analyst_alert_as_filed_and_free_gets_the_digest(self):
        from parallx_db.accounts import DEFAULT_PLANS
        from parallx_db.alerts import mode_for
        self.assertEqual({p: mode_for(v["entitlements"]) for p, v in DEFAULT_PLANS.items()},
                         {"free": "digest", "investor": "instant", "analyst": "instant"})
        self.assertEqual(mode_for({"filing_alerts": True}), "instant", "staff: every feature")
        self.assertEqual(mode_for({}), "digest", "a plan that doesn't say")

    def test_the_alerting_forms_are_a_setting(self):
        from parallx_db.alerts import alert_forms
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ALERT_FORMS", None)
            self.assertEqual(alert_forms(), {"10-K", "10-Q", "8-K", "20-F", "40-F", "6-K"})
        with mock.patch.dict(os.environ, {"ALERT_FORMS": " 8-k, 10-K ,"}):
            self.assertEqual(alert_forms(), {"8-K", "10-K"})


class Words(unittest.TestCase):
    def render(self, kind="instant", **payload):
        from workers import alerts
        body = {"kind": kind, "links": LINKS, "filings": [item()], **payload}
        return alerts.render(kind, body, to="you@example.com", key="parallx-alert-1")

    def test_an_instant_alert_says_what_was_filed_when_and_in_which_session(self):
        m = self.render()
        self.assertEqual(m.subject, "NVDA filed an 8-K (current report): results of operations")
        for line in ("NVIDIA CORP", "Accepted by EDGAR: Wed 9 Dec 2026, 4:05 p.m. ET",
                     "Trading session: After-hours (4:00–8:00 p.m. ET)", "Items: 2.02, 9.01",
                     "An 8-K reports an event, so there is nothing to compare it with.",
                     f"Open in Parallx: {APP}/filings/{A1}",
                     "On EDGAR: https://www.sec.gov/Archives/edgar/data/1045810/",
                     "They are not investment advice.",
                     f"Unsubscribe from these emails: {APP}/unsubscribe?token=tok",
                     "You get this because you research NVDA on Parallx."):
            self.assertIn(line, m.text)
        self.assertIn(f'href="{APP}/filings/{A1}"', m.html)
        self.assertEqual((m.to, m.key), ("you@example.com", "parallx-alert-1"))

    def test_every_email_has_a_one_click_unsubscribe(self):
        for m in (self.render(), self.render("digest", digest={"time": "07:00",
                                                              "timezone": "America/New_York"})):
            self.assertEqual(m.headers, {
                "List-Unsubscribe": f"<{APP}/api/alerts/unsubscribe?token=tok>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"})
            self.assertIn(f'href="{APP}/unsubscribe?token=tok"', m.html)

    def test_a_change_is_stated_only_with_the_paragraph_that_shows_it(self):
        m = self.render(filings=[item(form_type="10-K", form_name="annual report",
                                      about="for the fiscal year ended 2026-01-25",
                                      items=[], changes=CHANGES)])
        self.assertEqual(m.subject, "NVDA filed a 10-K (annual report) for the fiscal year "
                                    "ended 2026-01-25")
        self.assertIn("- H20 Newly Disclosed. First mentioned in this 10-K.", m.text)
        self.assertIn("“We are required to obtain a license for H20 <exports> to China.” (p. 31)",
                      m.text)
        self.assertIn(f"The paragraph: {APP}/evidence/7?cite=7%3Ap3&entity=h20", m.text)
        self.assertIn("- 2 more on the filing's page.", m.text)
        self.assertIn("H20 &lt;exports&gt;", m.html, "quotes are escaped")
        self.assertNotIn("<exports>", m.html)

    def test_the_trade_date_is_said_when_it_is_not_the_days(self):
        m = self.render(filings=[item(
            accepted_at="2026-12-10T02:15:00+00:00", accepted_label="Wed 9 Dec 2026, 9:15 p.m. ET",
            session={"kind": "overnight", "label": "Overnight session (9:00 p.m.–3:55 a.m. ET)",
                     "trade_date": "2026-12-10"})])
        self.assertIn("Trading session: Overnight session (9:00 p.m.–3:55 a.m. ET); trades carry "
                      "Thu 10 Dec's date", m.text)

    def test_a_digest_lists_the_filings_and_counts_the_rest(self):
        filings = [item(), item(accession=A2, ticker="MSFT", company="MICROSOFT CORP",
                                form_type="10-Q", form_name="quarterly report",
                                about="for the period ended 2026-09-30", items=[]),
                   item(accession=A3, ticker="AAPL"), item(ticker="AMZN")]
        m = self.render("digest", filings=filings, more=2,
                        digest={"time": "07:00", "timezone": "America/New_York"})
        self.assertEqual(m.subject, "Your Parallx digest: 6 new filings (NVDA, MSFT, AAPL "
                                    "and more)")
        self.assertIn("MSFT filed a 10-Q (quarterly report) for the period ended 2026-09-30",
                      m.text)
        self.assertIn(f"And 2 more: {APP}", m.text)
        self.assertIn("It comes at 07:00 America/New_York.", m.text)
        one = self.render("digest", digest={"time": "07:00", "timezone": "Asia/Kolkata"})
        self.assertEqual(one.subject, "Your Parallx digest: 1 new filing (NVDA)")

    def test_a_retry_renders_the_same_message(self):
        self.assertEqual(self.render(), self.render())

    def test_no_advice_in_any_alert(self):
        from workers import alerts
        for m in (self.render(), self.render("digest", digest={"time": "07:00",
                                                              "timezone": "UTC"}),
                  self.render(filings=[item(changes=CHANGES)])):
            self.assertIsNone(ADVICE.search(m.subject + m.text + m.html), m.subject)
        self.assertIsNone(ADVICE.search(alerts.NOT_ADVICE))


class Transports(unittest.TestCase):
    def message(self):
        from workers.mail import Message
        return Message(to="you@example.com", subject="NVDA filed an 8-K", text="text",
                       html="<p>html</p>", key="parallx-alert-abc",
                       headers={"List-Unsubscribe": "<http://app.test/u>",
                                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"})

    def test_settings_come_from_the_environment_only(self):
        from workers import mail
        self.assertEqual(mail.from_env({}).name, "log", "development: the log")
        self.assertIsNone(mail.from_env({"APP_ENV": "production"}), "production: off")
        smtp = mail.from_env({"MAIL_TRANSPORT": "smtp", "MAIL_FROM": "Parallx <a@example.com>",
                              "SMTP_HOST": "smtp.example.com", "SMTP_USERNAME": "u",
                              "SMTP_PASSWORD": "p"})
        self.assertEqual((smtp.name, smtp.host, smtp.port, smtp.security, smtp.idempotent),
                         ("smtp", "smtp.example.com", 587, "starttls", False))
        on_465 = mail.from_env({"MAIL_TRANSPORT": "smtp", "MAIL_FROM": "a@example.com",
                                "SMTP_HOST": "h", "SMTP_PORT": "465"})
        self.assertEqual((on_465.port, on_465.security), (465, "ssl"))
        resend = mail.from_env({"MAIL_TRANSPORT": "Resend", "MAIL_FROM": "a@example.com",
                                "RESEND_API_KEY": "re_test", "MAIL_REPLY_TO": "b@example.com"})
        self.assertEqual((resend.name, resend.idempotent, resend.reply_to),
                         ("resend", True, "b@example.com"))

    def test_a_setting_that_doesnt_add_up_is_named(self):
        from workers import mail
        for env, says in (
                ({"APP_ENV": "production", "MAIL_TRANSPORT": "log"}, "production needs"),
                ({"MAIL_TRANSPORT": "carrier-pigeon"}, "use log, smtp or resend"),
                ({"MAIL_TRANSPORT": "smtp", "SMTP_HOST": "h"}, "needs MAIL_FROM"),
                ({"MAIL_TRANSPORT": "smtp", "MAIL_FROM": "a@example.com"}, "needs SMTP_HOST"),
                ({"MAIL_TRANSPORT": "smtp", "MAIL_FROM": "a@example.com", "SMTP_HOST": "h",
                  "SMTP_SECURITY": "tls13"}, "use starttls, ssl or none"),
                ({"MAIL_TRANSPORT": "smtp", "MAIL_FROM": "a@example.com", "SMTP_HOST": "h",
                  "SMTP_PORT": "twenty-five"}, "SMTP_PORT"),
                ({"MAIL_TRANSPORT": "resend", "MAIL_FROM": "a@example.com"}, "RESEND_API_KEY")):
            with self.assertRaises(mail.MailConfigError) as e:
                mail.from_env(env)
            self.assertIn(says, str(e.exception))
            self.assertTrue(mail.problems(env))
        self.assertEqual(mail.problems({}), [])
        self.assertIn("APP_URL", mail.problems({
            "APP_ENV": "production", "MAIL_TRANSPORT": "resend", "MAIL_FROM": "a@example.com",
            "RESEND_API_KEY": "re_test", "APP_URL": "http://insecure.example.com"})[0])

    def test_the_log_transport_writes_the_email_and_sends_nothing(self):
        from workers.mail import LogTransport
        with self.assertLogs("parallx.mail", "INFO") as logs:
            out = LogTransport().send(self.message())
        self.assertEqual((out.result, out.provider_id), ("sent", "log:parallx-alert-abc"))
        self.assertIn("Subject: NVDA filed an 8-K", logs.output[0])
        self.assertIn("List-Unsubscribe-Post: List-Unsubscribe=One-Click", logs.output[0])

    def test_resend_says_what_became_of_a_send(self):
        import httpx
        from workers.mail import ResendTransport
        calls = []

        def answer(status, body=None, raises=None):
            def post(url, json, headers, timeout):
                calls.append((url, json, headers))
                if raises:
                    raise raises
                return httpx.Response(status, json=body or {})
            return ResendTransport("re_test", sender="Parallx <a@example.com>", post=post,
                                   min_interval=0).send(self.message())

        sent = answer(200, {"id": "email_1"})
        self.assertEqual((sent.result, sent.provider_id), ("sent", "email_1"))
        url, body, headers = calls[0]
        self.assertEqual(url, "https://api.resend.com/emails")
        self.assertEqual(headers["Idempotency-Key"], "parallx-alert-abc")
        self.assertEqual(headers["Authorization"], "Bearer re_test")
        self.assertEqual((body["to"], body["headers"]["List-Unsubscribe-Post"]),
                         (["you@example.com"], "List-Unsubscribe=One-Click"))
        request = httpx.Request("POST", "https://api.resend.com/emails")
        for got, want in (
                (answer(429, {"name": "rate_limit_exceeded"}), "retry"),
                (answer(401, {"name": "missing_api_key"}), "retry"),
                (answer(409, {"name": "concurrent_idempotent_requests"}), "unknown"),
                (answer(500, {"name": "internal_server_error"}), "unknown"),
                (answer(422, {"name": "validation_error"}), "failed"),
                (answer(0, raises=httpx.ConnectError("refused", request=request)), "retry"),
                (answer(0, raises=httpx.ReadTimeout("slow", request=request)), "unknown")):
            self.assertEqual(got.result, want, got.error)

    def test_smtp_says_what_became_of_a_send(self):
        from workers.mail import SmtpTransport

        class Server:
            fail_at = None
            sent: list = []

            def __init__(self, host, port, timeout):
                if Server.fail_at == "connect":
                    raise ConnectionRefusedError("refused")

            def starttls(self, context):
                if Server.fail_at == "starttls":
                    raise smtplib.SMTPNotSupportedError("no STARTTLS")

            def login(self, user, password):
                pass

            def send_message(self, msg):
                raise_ = {"recipients": smtplib.SMTPRecipientsRefused({"you@example.com": (550, b"no")}),
                          "busy": smtplib.SMTPDataError(451, b"try later"),
                          "spam": smtplib.SMTPDataError(554, b"rejected"),
                          "dropped": smtplib.SMTPServerDisconnected("gone")}.get(Server.fail_at)
                if raise_:
                    raise raise_
                Server.sent.append(msg)
                return {}

            def quit(self):
                pass

        t = SmtpTransport("smtp.example.com", 587, username="u", password="p",
                          security="starttls", sender="Parallx <alerts@example.com>")
        with mock.patch("workers.mail.smtplib.SMTP", Server):
            sent = t.send(self.message())
            self.assertEqual((sent.result, sent.provider_id),
                             ("sent", "<parallx-alert-abc@example.com>"))
            [msg] = Server.sent
            self.assertEqual(msg["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
            self.assertEqual([p.get_content_type() for p in msg.iter_parts()],
                             ["text/plain", "text/html"])
            for fail, want in (("connect", "retry"), ("starttls", "retry"),
                               ("recipients", "failed"), ("busy", "retry"), ("spam", "failed"),
                               ("dropped", "unknown")):
                Server.fail_at = fail
                self.assertEqual(t.send(self.message()).result, want, fail)


class PollSchedule(unittest.TestCase):
    def test_every_minute_in_edgars_filing_hours_and_ten_otherwise(self):
        from workers.sync_worker import poll_every
        from parallx_parser.market import ET
        minute, ten = timedelta(minutes=1), timedelta(minutes=10)
        for when, want in ((datetime(2026, 12, 9, 6, 0), minute), (datetime(2026, 12, 9, 16, 5), minute),
                           (datetime(2026, 12, 9, 21, 59), minute), (datetime(2026, 12, 9, 22, 0), ten),
                           (datetime(2026, 12, 9, 5, 49), ten), (datetime(2026, 12, 12, 12, 0), ten)):
            self.assertEqual(poll_every(when.replace(tzinfo=ET)), want, when)

    def test_the_first_look_of_the_day_is_when_the_hours_start(self):
        from workers.sync_worker import poll_every
        from parallx_parser.market import ET
        for when, want in ((datetime(2026, 12, 9, 5, 52), timedelta(minutes=8)),
                           (datetime(2026, 12, 9, 5, 59, 30), timedelta(seconds=30)),
                           (datetime(2026, 12, 14, 5, 55), timedelta(minutes=5)),   # Monday
                           (datetime(2026, 12, 13, 5, 55), timedelta(minutes=10)),  # Sunday
                           (datetime(2026, 12, 11, 23, 55), timedelta(minutes=10)), # Friday night
                           (datetime(2027, 3, 15, 5, 51), timedelta(minutes=9))):   # after DST began
            self.assertEqual(poll_every(when.replace(tzinfo=ET)), want, when)
        # from UTC, as the worker's clock gives it: 10:55 UTC is 5:55 a.m. EST
        self.assertEqual(poll_every(datetime(2026, 12, 9, 10, 55, tzinfo=timezone.utc)),
                         timedelta(minutes=5))


# ---------------------------------------------------------------- database


class _People:
    """Six people, two companies, plans as above, no filings yet."""

    def setUp(self):
        from parallx_db import (INTERNAL_ORG_SLUG, Company, CompanyAccess, Organization,
                                Subscription, User, session_scope)
        from parallx_db.accounts import ensure_plans
        from test_evidence_e2e import _reset_schema
        _reset_schema()
        p = mock.patch.dict(os.environ, {"APP_URL": APP})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("ALERT_FORMS", None)
        with session_scope(DSN) as db:
            ensure_plans(db)
            people = Organization(slug="people", name="People")
            internal = Organization(slug=INTERNAL_ORG_SLUG, name="Parallx (internal)",
                                    is_internal=True)
            nvda = Company(cik=NVDA_CIK, ticker="NVDA", name="NVIDIA CORP")
            msft = Company(cik=MSFT_CIK, ticker="MSFT", name="MICROSOFT CORP")
            db.add_all([people, internal, nvda, msft])
            db.flush()
            self.company = {"NVDA": nvda.id, "MSFT": msft.id}
            self.user = {}
            for who, plan, org, role, verified, tickers in (
                    ("paid", "investor", people, "member", True, ["NVDA"]),
                    ("analyst", "analyst", people, "member", True, ["NVDA"]),
                    ("free", None, people, "member", True, ["NVDA", "MSFT"]),
                    ("staff", None, internal, "platform_admin", True, ["NVDA"]),
                    ("unverified", "investor", people, "member", False, ["NVDA"]),
                    ("elsewhere", "investor", people, "member", True, ["MSFT"])):
                u = User(organization_id=org.id, email=f"{who}@example.com", role=role,
                         email_verified=verified)
                db.add(u)
                db.flush()
                self.user[who] = u.id
                if plan:
                    db.add(Subscription(
                        user_id=u.id, plan_id=plan, billing_provider="stripe",
                        provider_customer_id=f"cus_{who}", provider_subscription_id=f"sub_{who}",
                        status="active", billing_interval="month",
                        current_period_start=NOW - timedelta(days=10),
                        current_period_end=NOW + timedelta(days=20)))
                for t in tickers:
                    db.add(CompanyAccess(user_id=u.id, company_id=self.company[t],
                                         access_source="staff" if role != "member" else
                                         "plan" if plan else "free_credit", status="active"))

    def file(self, ticker: str, accession: str, form: str = "8-K", *, at: datetime,
             news: bool = True, items: str | None = "2.02,9.01",
             report: date | None = None) -> None:
        """A filing indexed by the sync worker: news when it was found on the
        latest-filings feed a minute after EDGAR accepted it."""
        from parallx_db import Filing, session_scope
        with session_scope(DSN) as db:
            db.add(Filing(company_id=self.company[ticker], accession=accession, form_type=form,
                          filed_date=at.date(), accepted_at=at, report_date=report,
                          items=items if form.startswith(("8-K", "6-K")) else None,
                          news_at=at + timedelta(minutes=1) if news else None))

    def store(self, fn, *args, **kw):
        from parallx_db import session_scope
        with session_scope(DSN) as db:
            return fn(db, *args, **kw)

    def deliver(self, box, now):
        from workers import alerts
        return alerts.deliver(DSN, transport=box, app_url=APP, now=now)

    def deliveries(self) -> dict:
        from sqlalchemy import select
        from parallx_db import AlertDelivery, Filing, User, session_scope
        with session_scope(DSN) as db:
            rows = db.execute(select(User.email, Filing.accession, AlertDelivery.mode,
                                     AlertDelivery.status, AlertDelivery.reason)
                              .join(User, User.id == AlertDelivery.user_id)
                              .join(Filing, Filing.id == AlertDelivery.filing_id)).all()
        return {(e.split("@")[0], acc): (mode, status, reason)
                for e, acc, mode, status, reason in rows}

    def emails(self) -> dict:
        """Each email's key: (kind, status, attempts, maybe_sent)."""
        from sqlalchemy import select
        from parallx_db import AlertEmail, session_scope
        with session_scope(DSN) as db:
            return {e.key: (e.kind, e.status, e.attempts, e.maybe_sent)
                    for e in db.execute(select(AlertEmail)).scalars()}

    def prefs(self, who: str):
        from parallx_db import alerts as store
        from parallx_db import session_scope
        with session_scope(DSN) as db:
            p = store.preferences(db, self.user[who], now=NOW)
            db.expunge(p)
            return p


INSTANT = ["analyst@example.com", "paid@example.com", "staff@example.com"]


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class Gating(_People, unittest.TestCase):
    def test_paid_plans_and_staff_as_filed_free_in_the_digest(self):
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        fo = self.store(store.fan_out, now=NOW)
        self.assertEqual((fo.filings, fo.instant, fo.digest, fo.skipped), (1, 3, 1, 1))
        self.assertEqual(self.deliveries(), {
            ("paid", A1): ("instant", "queued", None),
            ("analyst", A1): ("instant", "queued", None),
            ("staff", A1): ("instant", "queued", None),
            ("free", A1): ("digest", "queued", None),
            ("unverified", A1): ("instant", "skipped", "email_unverified"),
        }, "elsewhere researches Microsoft, not NVIDIA: nothing")

    def test_a_subscription_that_ended_is_the_digest(self):
        from sqlalchemy import update
        from parallx_db import Subscription, session_scope
        from parallx_db import alerts as store
        with session_scope(DSN) as db:
            db.execute(update(Subscription).where(Subscription.user_id == self.user["paid"])
                       .values(status="canceled"))
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        self.store(store.fan_out, now=NOW)
        self.assertEqual(self.deliveries()[("paid", A1)], ("digest", "queued", None))

    def test_a_plan_that_lapses_before_the_email_sends_it_to_the_digest(self):
        from sqlalchemy import update
        from parallx_db import Subscription, session_scope
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        self.store(store.fan_out, now=NOW)
        with session_scope(DSN) as db:
            db.execute(update(Subscription).where(Subscription.user_id == self.user["paid"])
                       .values(status="canceled"))
        box = Outbox()
        self.deliver(box, NOW)
        self.assertEqual(sorted(m.to for m in box.attempts),
                         ["analyst@example.com", "staff@example.com"])
        self.assertEqual(self.deliveries()[("paid", A1)], ("digest", "queued", None))
        self.deliver(box, NEXT_DIGEST)
        self.assertEqual([m.subject for m in box.to("paid")],
                         ["Your Parallx digest: 1 new filing (NVDA)"])

    def test_late_news_goes_in_the_digest(self):
        """An instant alert not sent within six hours (email was off, the
        worker was down) is not news any more: it waits for the digest."""
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(hours=8))
        self.store(store.fan_out, now=NOW - timedelta(hours=7))
        box = Outbox()
        self.deliver(box, NOW)
        self.assertEqual(box.attempts, [])
        self.assertEqual(self.deliveries()[("paid", A1)], ("digest", "queued", None))

    def test_only_news_of_the_alerting_forms(self):
        from parallx_db import alerts as store
        self.file("NVDA", A1, "10-K", at=NOW - timedelta(days=300), news=False)  # a backfill
        self.file("NVDA", A2, "4", at=NOW - timedelta(minutes=9))     # an insider's Form 4
        self.file("NVDA", A3, "10-K/A", at=NOW - timedelta(minutes=8))
        fo = self.store(store.fan_out, now=NOW)
        self.assertEqual((fo.filings, fo.instant, fo.digest), (2, 0, 0))
        self.assertEqual(self.deliveries(), {})
        with mock.patch.dict(os.environ, {"ALERT_FORMS": "8-K"}):
            self.file("MSFT", B1, "10-Q", at=NOW - timedelta(minutes=5), report=date(2026, 9, 30))
            self.assertEqual(self.store(store.fan_out, now=NOW).filings, 1)
        self.assertEqual(self.deliveries(), {})

    def test_turned_off_or_unproven_addresses_are_skipped(self):
        from parallx_db import alerts as store
        token = self.prefs("paid").unsubscribe_token
        self.assertIsNotNone(self.store(store.set_enabled_by_token, token, False, now=NOW))
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        self.deliver(box, NOW)
        self.assertEqual(self.deliveries()[("paid", A1)], ("instant", "skipped", "alerts_off"))
        self.assertEqual(box.to("paid"), [])
        self.assertIsNone(self.store(store.set_enabled_by_token, "x" * 43, False, now=NOW),
                          "a token nobody has changes nothing")


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class ExactlyOnce(_People, unittest.TestCase):
    def test_a_filing_reaches_each_person_once_however_often_the_worker_runs(self):
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        r = self.deliver(box, NOW)
        self.assertEqual((r.filings, r.queued, r.composed, r.sent), (1, 4, 3, 3))
        for later in (NOW, NOW + timedelta(minutes=1), NOW + timedelta(hours=3)):
            self.assertFalse(self.deliver(box, later), later)
        self.assertEqual(sorted(m.to for m in box.attempts), INSTANT)
        self.assertEqual({m.subject for m in box.attempts},
                         {"NVDA filed an 8-K (current report): results of operations"})
        self.assertEqual(box.to("free"), [], "Free waits for the digest")

        self.deliver(box, NEXT_DIGEST)
        self.deliver(box, NEXT_DIGEST + timedelta(minutes=1))
        self.deliver(box, NEXT_DIGEST + timedelta(days=1))
        [digest] = box.to("free")
        self.assertEqual(digest.subject, "Your Parallx digest: 1 new filing (NVDA)")
        self.assertEqual(len(box.attempts), 4, "nobody heard of it twice")
        self.assertEqual(self.deliveries()[("free", A1)], ("digest", "emailed", None))

    def test_fanning_out_again_queues_nobody_twice(self):
        from sqlalchemy import update
        from parallx_db import Filing, session_scope
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        self.store(store.fan_out, now=NOW)
        before = self.deliveries()
        with session_scope(DSN) as db:            # as if the mark were lost
            db.execute(update(Filing).values(fanned_out_at=None))
        again = self.store(store.fan_out, now=NOW)
        self.assertEqual((again.filings, again.instant, again.digest, again.skipped),
                         (1, 0, 0, 0))
        self.assertEqual(self.deliveries(), before)

    def test_two_workers_never_take_the_same_filing_or_email(self):
        from parallx_db import session_scope
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        with session_scope(DSN) as a:
            self.assertEqual(store.fan_out(a, now=NOW).filings, 1)
            with session_scope(DSN) as b:
                self.assertEqual(store.fan_out(b, now=NOW).filings, 0)
        with session_scope(DSN) as a:
            self.assertEqual(len(store.compose_instant(a, app_url=APP, now=NOW)), 3)
            with session_scope(DSN) as b:
                self.assertEqual(store.compose_instant(b, app_url=APP, now=NOW), [])
        with session_scope(DSN) as a:
            first = store.claim_email(a, transport="fake", idempotent=False, now=NOW)
            with session_scope(DSN) as b:
                second = store.claim_email(b, transport="fake", idempotent=False, now=NOW)
                self.assertNotEqual(first.id, second.id)

    def test_a_send_that_certainly_failed_is_tried_again_later(self):
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox(answer=lambda m, tries: "retry" if tries == 1 else "sent")
        r = self.deliver(box, NOW)
        self.assertEqual((r.sent, r.retrying), (0, 3))
        self.deliver(box, NOW + timedelta(seconds=30))
        self.assertEqual(len(box.attempts), 3, "not before its backoff")
        r = self.deliver(box, NOW + timedelta(minutes=2))
        self.assertEqual(r.sent, 3)
        self.assertEqual({k: box.keys().count(k) for k in box.keys()},
                         {k: 2 for k in set(box.keys())}, "the same email, the same key")
        self.assertEqual({v[1:] for v in self.emails().values()}, {("sent", 2, False)})

    def test_an_email_that_may_have_gone_is_never_sent_again(self):
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox(answer=lambda m, tries: "unknown")
        r = self.deliver(box, NOW)
        self.assertEqual(r.unconfirmed, 3)
        self.deliver(box, NOW + timedelta(hours=1))
        self.assertEqual(len(box.attempts), 3)
        self.assertEqual({v[1:] for v in self.emails().values()}, {("unconfirmed", 1, True)})

    def test_a_transport_that_raises_may_have_sent(self):
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox(answer=lambda m, tries: RuntimeError("the socket broke mid-DATA"))
        with self.assertLogs("parallx.alerts", "ERROR"):
            r = self.deliver(box, NOW)
        self.assertEqual(r.unconfirmed, 3)
        self.deliver(box, NOW + timedelta(hours=1))
        self.assertEqual(len(box.attempts), 3)

    def test_an_idempotent_transport_tries_again_under_the_same_key(self):
        from parallx_db.alerts import IDEMPOTENCY_WINDOW
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox(idempotent=True, answer=lambda m, tries: "unknown" if tries == 1 else "sent")
        self.assertEqual(self.deliver(box, NOW).retrying, 3)
        self.assertEqual(self.deliver(box, NOW + timedelta(minutes=2)).sent, 3)
        by_key: dict = {}
        for m in box.attempts:
            by_key.setdefault(m.key, []).append(m)
        self.assertTrue(all(len(ms) == 2 and ms[0] == ms[1] for ms in by_key.values()),
                        "the same message, so the provider recognises the repeat")

        # past the provider's memory of the key, a maybe-sent email is not resent
        self.file("NVDA", A2, at=NOW + timedelta(minutes=30))
        later = Outbox(idempotent=True, answer=lambda m, tries: "unknown")
        self.deliver(later, NOW + timedelta(minutes=35))
        self.deliver(later, NOW + timedelta(minutes=35) + IDEMPOTENCY_WINDOW)
        instant = [m.key for m in later.attempts if m.subject.startswith("NVDA filed")]
        self.assertEqual(len(instant), 3, "once each, not again a day later")
        self.assertEqual(sorted(v[1] for k, v in self.emails().items() if k in instant),
                         ["unconfirmed"] * 3)

    def test_a_sender_that_stopped_mid_send(self):
        from parallx_db import session_scope
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        self.store(store.fan_out, now=NOW)
        self.store(store.compose_instant, app_url=APP, now=NOW)
        with session_scope(DSN) as db:                 # claimed, then the worker died
            crashed = store.claim_email(db, transport="fake", idempotent=False, now=NOW).key
        box = Outbox()
        self.deliver(box, NOW + timedelta(minutes=5))
        self.assertEqual(len(box.attempts), 2, "the other two")
        self.assertEqual(self.emails()[crashed][1], "sending", "still its sender's, for now")
        self.deliver(box, NOW + timedelta(minutes=11))
        self.assertNotIn(crashed, box.keys(), "it may have gone: not sent again")
        self.assertEqual(self.emails()[crashed][1:], ("unconfirmed", 1, True))

    def test_a_sender_that_stopped_mid_send_through_an_idempotent_transport(self):
        from parallx_db import session_scope
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        self.store(store.fan_out, now=NOW)
        self.store(store.compose_instant, app_url=APP, now=NOW)
        with session_scope(DSN) as db:
            crashed = store.claim_email(db, transport="resend", idempotent=True, now=NOW).key
        box = Outbox(name="resend", idempotent=True)
        self.deliver(box, NOW + timedelta(minutes=11))
        self.assertEqual(box.keys().count(crashed), 1, "again, under the key it had")
        self.assertEqual(self.emails()[crashed][1:], ("sent", 2, True))

    def test_a_refused_address_is_not_tried_again(self):
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox(answer=lambda m, tries: "failed")
        self.assertEqual(self.deliver(box, NOW).failed, 3)
        self.deliver(box, NOW + timedelta(hours=1))
        self.assertEqual(len(box.attempts), 3)

    def test_retries_end(self):
        from parallx_db.alerts import MAX_ATTEMPTS
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox(answer=lambda m, tries: "retry")
        for n in range(MAX_ATTEMPTS + 2):
            self.deliver(box, NOW + n * timedelta(hours=4))
        instant = [m.key for m in box.attempts if m.subject.startswith("NVDA filed")]
        self.assertEqual({k: instant.count(k) for k in instant},
                         {k: MAX_ATTEMPTS for k in set(instant)})
        self.assertEqual({v[1] for k, v in self.emails().items() if k in instant}, {"failed"})


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class Digest(_People, unittest.TestCase):
    def test_one_email_with_everything_since_the_last_newest_first(self):
        self.file("MSFT", B1, "10-Q", at=NOW - timedelta(hours=2), report=date(2026, 9, 30))
        self.file("NVDA", A2, "10-Q", at=NOW - timedelta(hours=1), report=date(2026, 10, 26))
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        self.deliver(box, NOW)
        self.assertEqual(box.to("free"), [])
        self.assertEqual(len(box.to("elsewhere")), 1, "Microsoft's 10-Q, as filed")
        self.deliver(box, NEXT_DIGEST)
        [d] = box.to("free")
        self.assertEqual(d.subject, "Your Parallx digest: 3 new filings (NVDA, MSFT)")
        said = [line for line in d.text.splitlines() if re.match(r"[A-Z]+ filed an? ", line)]
        self.assertEqual(said, [
            "NVDA filed an 8-K (current report): results of operations",
            "NVDA filed a 10-Q (quarterly report) for the period ended 2026-10-26",
            "MSFT filed a 10-Q (quarterly report) for the period ended 2026-09-30"])
        self.assertIn("Parallx hasn't read this filing yet, so it has no changes to cite.",
                      d.text)
        self.assertIn("Trading session: Regular session (9:30 a.m.–4:00 p.m. ET)", d.text)
        self.assertIsNone(ADVICE.search(d.text))

    def test_a_long_digest_lists_the_first_and_counts_the_rest(self):
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        self.file("NVDA", A2, at=NOW - timedelta(minutes=35))
        self.file("NVDA", A3, at=NOW - timedelta(minutes=45))
        box = Outbox()
        with mock.patch.object(store, "DIGEST_LIMIT", 2):
            self.deliver(box, NOW)
            self.deliver(box, NEXT_DIGEST)
        [d] = box.to("free")
        self.assertEqual(d.subject, "Your Parallx digest: 3 new filings (NVDA)")
        self.assertIn(f"And 1 more: {APP}", d.text)
        self.assertEqual(self.deliveries()[("free", A3)], ("digest", "emailed", None))

    def test_at_the_persons_time_in_their_zone(self):
        from parallx_db import alerts as store
        p = self.store(store.update_preferences, self.user["free"], digest_time=time(18, 30),
                       tz="Asia/Kolkata", now=NOW)
        self.assertEqual(p.next_digest_at, datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc))
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        self.deliver(box, NOW)
        self.deliver(box, NEXT_DIGEST)
        self.assertEqual(box.to("free"), [], "not at 7:00 in New York")
        self.deliver(box, datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc))
        [d] = box.to("free")
        self.assertIn("It comes at 18:30 Asia/Kolkata.", d.text)
        with self.assertRaises(ValueError):
            self.store(store.update_preferences, self.user["free"], tz="Mars/Olympus_Mons")

    def test_two_digests_are_never_closer_than_twenty_hours(self):
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        self.deliver(box, NOW)
        self.deliver(box, NEXT_DIGEST)
        self.assertEqual(len(box.to("free")), 1)
        # five minutes after the 7:00 digest, they move it to 8:00
        p = self.store(store.update_preferences, self.user["free"], digest_time=time(8, 0),
                       now=NEXT_DIGEST + timedelta(minutes=5))
        self.assertEqual(p.next_digest_at, datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc),
                         "tomorrow's 8:00, not today's")
        self.file("NVDA", A2, at=NEXT_DIGEST + timedelta(minutes=10))
        self.deliver(box, NEXT_DIGEST + timedelta(minutes=12))
        self.deliver(box, datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc))
        self.assertEqual(len(box.to("free")), 1)
        self.deliver(box, datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc))
        first, second = box.to("free")
        self.assertIn(A2, second.text)
        self.assertNotIn(A1, second.text)

    def test_nothing_filed_no_email(self):
        from parallx_db import alerts as store
        self.prefs("free")
        box = Outbox()
        self.deliver(box, NEXT_DIGEST)
        self.assertEqual(box.attempts, [])
        self.assertEqual(self.prefs("free").next_digest_at, NEXT_DIGEST + timedelta(days=1))
        self.assertIsNone(self.prefs("free").last_digest_at)
        self.assertEqual(self.store(store.compose_digests, app_url=APP, now=NEXT_DIGEST), [])

    def test_unsubscribed_then_back(self):
        from parallx_db import alerts as store
        token = self.prefs("free").unsubscribe_token
        self.store(store.set_enabled_by_token, token, False, now=NOW)
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        self.deliver(box, NOW)
        self.deliver(box, NEXT_DIGEST)
        self.assertEqual(box.to("free"), [])
        self.assertEqual(self.deliveries()[("free", A1)], ("digest", "skipped", "alerts_off"))
        self.store(store.set_enabled_by_token, token, True, now=NEXT_DIGEST + timedelta(hours=1))
        self.file("NVDA", A2, at=NEXT_DIGEST + timedelta(hours=2))
        self.deliver(box, NEXT_DIGEST + timedelta(hours=2, minutes=2))
        self.deliver(box, NEXT_DIGEST + timedelta(days=1))
        [d] = box.to("free")
        self.assertIn(A2, d.text)
        self.assertNotIn(A1, d.text)

    def test_alerts_turned_off_before_the_digest_skip_whats_waiting(self):
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        box = Outbox()
        self.deliver(box, NOW)
        self.store(store.update_preferences, self.user["free"], enabled=False,
                   now=NOW + timedelta(hours=1))
        self.deliver(box, NEXT_DIGEST)
        self.assertEqual(box.to("free"), [])
        self.assertEqual(self.deliveries()[("free", A1)], ("digest", "skipped", "alerts_off"))


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class InTheApp(_People, unittest.TestCase):
    def test_free_sees_what_its_digest_has_and_paid_sees_everything(self):
        from parallx_db import alerts as store
        self.file("NVDA", A2, "10-Q", at=datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc),
                  report=date(2026, 10, 26))                     # 6 a.m.: before the digest
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))    # 4:05 p.m.: after it
        free = self.store(store.feed, self.user["free"], app_url=APP, mode="digest", now=NOW)
        self.assertEqual([i["accession"] for i in free["items"]], [A2])
        self.assertEqual((free["held"], free["listed_until"], free["next_digest_at"]),
                         (1, "2026-12-09T12:00:00+00:00", "2026-12-10T12:00:00+00:00"))
        self.assertEqual(free["items"][0]["session"]["kind"], "premarket")
        paid = self.store(store.feed, self.user["paid"], app_url=APP, mode="instant", now=NOW)
        self.assertEqual([i["accession"] for i in paid["items"]], [A1, A2])
        self.assertEqual((paid["held"], paid["next_digest_at"]), (None, None))
        self.assertEqual(paid["items"][0]["url"], f"{APP}/filings/{A1}")
        elsewhere = self.store(store.feed, self.user["elsewhere"], app_url=APP, mode="instant",
                               now=NOW)
        self.assertEqual((elsewhere["items"], elsewhere["companies"]), ([], 1))

    def test_after_a_digest_what_it_had_is_listed(self):
        from parallx_db import alerts as store
        self.file("NVDA", A1, at=NEXT_DIGEST - timedelta(minutes=20))
        box = Outbox()
        self.deliver(box, NEXT_DIGEST - timedelta(minutes=15))
        self.deliver(box, NEXT_DIGEST + timedelta(seconds=30))
        self.assertEqual(len(box.to("free")), 1)
        # they move the digest to 9:00 just after the 7:00 one went
        self.store(store.update_preferences, self.user["free"], digest_time=time(9, 0),
                   now=NEXT_DIGEST + timedelta(minutes=1))
        free = self.store(store.feed, self.user["free"], app_url=APP, mode="digest",
                          now=NEXT_DIGEST + timedelta(minutes=2))
        self.assertEqual(([i["accession"] for i in free["items"]], free["held"]), ([A1], 0))


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class WhatChanged(unittest.TestCase):
    """Three real NVIDIA 10-Ks, extracted (as test_timeline_e2e): the newest
    one's alert lists what changed, each with the paragraph that shows it."""

    @classmethod
    def setUpClass(cls):
        from sqlalchemy import select
        from parallx_db import Company, Document, Filing, session_scope
        from test_timeline_e2e import _ingest_and_extract
        _ingest_and_extract(filings=3)
        with session_scope(DSN) as db:
            company = db.execute(select(Company)).scalar_one()
            for d in db.execute(select(Document)).scalars():
                db.add(Filing(company_id=company.id, accession=d.accession, form_type="10-K",
                              filed_date=d.filed_at,
                              accepted_at=datetime.combine(d.filed_at, time(21, 5),
                                                           tzinfo=timezone.utc)))

    def item(self, accession, **kw):
        from sqlalchemy import select
        from parallx_db import Company, Filing, session_scope
        from parallx_db import alerts as store
        with session_scope(DSN) as db:
            f, c = db.execute(select(Filing, Company).join(Company)
                              .where(Filing.accession == accession)).one()
            return store.filing_item(db, f, c, app_url=APP, **kw)

    def test_the_newest_10k_lists_cited_changes(self):
        from test_timeline_e2e import FY26
        ch = self.item(FY26)["changes"]
        self.assertEqual((ch["status"], len(ch["items"]), ch["more"], ch["note"]),
                         ("changes", 3, 2, None))
        self.assertEqual(ch["items"][0]["title"], "H20 Newly Disclosed",
                         "what is new comes first")
        for c in ch["items"]:
            self.assertTrue(c["quote"])
            self.assertRegex(c["evidence_url"], rf"^{re.escape(APP)}/evidence/\d+\?cite=\d+")
            self.assertEqual(c["compared_with"], "FY2025 10-K")
            self.assertIsNone(ADVICE.search(c["title"] + c["summary"]))
        everything = self.item(FY26, limit=None)["changes"]
        self.assertEqual((len(everything["items"]), everything["more"]), (5, 0))

    def test_the_first_10k_has_nothing_to_compare_with(self):
        from test_timeline_e2e import FY24
        ch = self.item(FY24)["changes"]
        self.assertEqual((ch["status"], ch["items"]), ("baseline", []))
        self.assertIn("nothing earlier to compare it with", ch["note"])


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class Api(_People, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        import api.deps
        os.environ["DATABASE_URL"] = DSN
        api.deps._factory = None

    def key(self, who: str) -> dict:
        from parallx_db import ApiKey, session_scope
        from parallx_db.keys import display_prefix, hash_key, new_key
        key = new_key()
        with session_scope(DSN) as db:
            db.add(ApiKey(user_id=self.user[who], key_hash=hash_key(key),
                          prefix=display_prefix(key), name="tests"))
        return {"Authorization": f"Bearer {key}"}

    def client(self, who: str | None = None):
        import httpx
        from api.main import app
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t",
                                 headers=self.key(who) if who else {})

    async def test_settings(self):
        async with self.client("free") as c:
            s = (await c.get("/v1/me/alerts")).json()
            self.assertEqual((s["enabled"], s["mode"], s["digest_time"], s["timezone"], s["email"],
                              s["email_problem"]),
                             (True, "digest", "07:00", "America/New_York", "free@example.com",
                              None))
            self.assertIsNotNone(s["next_digest_at"])
            r = await c.post("/v1/me/alerts", json={"digest_time": "18:30",
                                                    "timezone": "Asia/Kolkata"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["digest_time"], r.json()["timezone"]),
                             ("18:30", "Asia/Kolkata"))
            r = await c.post("/v1/me/alerts", json={"timezone": "Mars/Olympus_Mons"})
            self.assertEqual((r.status_code, r.json()["error"]), (422, "unknown_timezone"))
            r = await c.post("/v1/me/alerts", json={"digest_time": "25:00"})
            self.assertEqual(r.status_code, 422)
            r = await c.post("/v1/me/alerts", json={"enabled": False})
            self.assertEqual((r.json()["enabled"], r.json()["next_digest_at"]), (False, None))
        async with self.client("paid") as c:
            s = (await c.get("/v1/me/alerts")).json()
            self.assertEqual((s["mode"], s["next_digest_at"]), ("instant", None))
        async with self.client("unverified") as c:
            self.assertEqual((await c.get("/v1/me/alerts")).json()["email_problem"],
                             "email_unverified")
        async with self.client() as c:
            self.assertEqual((await c.get("/v1/me/alerts")).status_code, 401)

    async def test_the_list_follows_the_plan(self):
        from parallx_db.alerts import previous_digest
        now = datetime.now(timezone.utc)
        last = previous_digest(now, time(7), "America/New_York")
        self.file("NVDA", A2, "10-Q", at=last - timedelta(hours=1), report=date(2026, 10, 26))
        self.file("NVDA", A1, at=last + (now - last) / 2)
        async with self.client("free") as c:
            f = (await c.get("/v1/me/filings")).json()
        self.assertEqual(([i["accession"] for i in f["items"]], f["held"], f["mode"]),
                         ([A2], 1, "digest"))
        async with self.client("paid") as c:
            f = (await c.get("/v1/me/filings?limit=5")).json()
        self.assertEqual(([i["accession"] for i in f["items"]], f["held"], f["mode"]),
                         ([A1, A2], None, "instant"))

    async def test_a_filings_page(self):
        self.file("NVDA", A1, at=NOW - timedelta(minutes=25))
        async with self.client("free") as c:
            r = await c.get(f"/v1/filings/{A1}")
            self.assertEqual(r.status_code, 200, r.text)
            f = r.json()
            self.assertEqual((f["ticker"], f["form_type"], f["items"], f["session"]["kind"],
                              f["changes"]["status"], f["url"]),
                             ("NVDA", "8-K", ["2.02", "9.01"], "after_hours", "not_compared",
                              f"{APP}/filings/{A1}"))
            r = await c.get("/v1/filings/0000000000-00-000000")
            self.assertEqual((r.status_code, r.json()["error"]), (404, "unknown_filing"))
            r = await c.get("/v1/filings/latest")
            self.assertEqual(r.status_code, 200, "the newest filings are still there")
            self.assertIsInstance(r.json(), list)
        async with self.client("elsewhere") as c:
            r = await c.get(f"/v1/filings/{A1}")
            self.assertEqual((r.status_code, r.json()["error"]), (403, "research_required"))

    async def test_one_click_unsubscribe(self):
        token = self.prefs("free").unsubscribe_token
        async with self.client() as c:                 # no sign-in: the link is enough
            r = await c.get("/v1/alerts/unsubscribe", params={"token": token})
            self.assertEqual(r.status_code, 303)
            self.assertTrue(r.headers["location"].startswith(f"{APP}/unsubscribe?token="))
            self.assertTrue(self.prefs("free").enabled, "a GET changes nothing")
            r = await c.post("/v1/alerts/unsubscribe", params={"token": token})
            self.assertEqual((r.status_code, r.json()), (200, {"enabled": False}))
            self.assertFalse(self.prefs("free").enabled)
            r = await c.post("/v1/alerts/resubscribe", params={"token": token})
            self.assertEqual(r.json(), {"enabled": True})
            self.assertTrue(self.prefs("free").enabled)
            r = await c.post("/v1/alerts/unsubscribe", params={"token": "x" * 43})
            self.assertEqual((r.status_code, r.json()["error"]), (404, "unknown_token"))
            r = await c.post("/v1/alerts/unsubscribe", params={"token": "short"})
            self.assertEqual(r.status_code, 422)


@unittest.skipUnless(DSN, "set TEST_DATABASE_URL to run")
class FromTheFeed(_Edgar, unittest.TestCase):
    """End to end: NVIDIA files on the fixture EDGAR's latest-filings feed; one
    turn of the sync worker's loop indexes it and emails the Iix subscriber —
    into the log, as MAIL_TRANSPORT=log does in development. The Free account
    hears of it only in its digest."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"APP_URL": APP})
        p.start()
        self.addCleanup(p.stop)

    def people(self):
        from sqlalchemy import select
        from parallx_db import (Company, CompanyAccess, Organization, Subscription, User,
                                session_scope)
        from parallx_db.accounts import ensure_plans
        with session_scope(DSN) as db:
            ensure_plans(db)
            org = Organization(slug="people", name="People")
            db.add(org)
            db.flush()
            nvda = db.execute(select(Company).where(Company.ticker == "NVDA")).scalar_one()
            for who, plan in (("paid", "investor"), ("free", None)):
                u = User(organization_id=org.id, email=f"{who}@example.com",
                         email_verified=True)
                db.add(u)
                db.flush()
                db.add(CompanyAccess(user_id=u.id, company_id=nvda.id, status="active",
                                     access_source="plan" if plan else "free_credit"))
                if plan:
                    db.add(Subscription(user_id=u.id, plan_id=plan, billing_provider="stripe",
                                        provider_customer_id="cus_1", provider_subscription_id="sub_1",
                                        status="active", billing_interval="month"))

    def test_a_filing_on_the_feed_is_emailed_to_paid_at_once_and_to_free_in_the_digest(self):
        from sqlalchemy import select
        from parallx_db import AlertPreference, User, session_scope
        from test_ingest_e2e import fixture_origin
        from test_sync import NEW_8K, NEW_10Q
        from workers import alerts, sync_worker
        from workers.mail import LogTransport

        clock = [datetime.now(timezone.utc)]
        w = sync_worker.Watch(DSN, every=sync_worker.POLL_EVERY, clock=lambda: clock[0],
                              sleep=lambda s: None, transport=LogTransport())
        with fixture_origin(self.tree):
            sync_worker.backfill(DSN, self.universe)       # NVIDIA's history: not news
            self.people()
            self.publish(with_new=True)                     # then it files
            with self.assertLogs("parallx.mail", "INFO") as mail:
                self.assertEqual(w.turn(), "poll")
        emails = [m for m in mail.output if "not sent: MAIL_TRANSPORT=log" in m]
        self.assertEqual(len(emails), 2, "the 10-Q and the 8-K")
        self.assertTrue(all("To: paid@example.com" in m for m in emails))
        self.assertTrue(any("Subject: NVDA filed an 8-K (current report): results of operations"
                            in m for m in emails))
        self.assertTrue(all(f"{APP}/api/alerts/unsubscribe?token=" in m for m in emails))

        # the next turns: nothing new for anyone
        clock[0] += timedelta(minutes=2)
        with self.assertLogs("parallx", "INFO") as quiet:
            w.turn()
            logging.getLogger("parallx.test").info("turned")
        self.assertFalse(any("not sent: MAIL_TRANSPORT=log" in m for m in quiet.output))

        with session_scope(DSN) as db:
            due = db.execute(select(AlertPreference.next_digest_at).join(
                User, User.id == AlertPreference.user_id).where(
                User.email == "free@example.com")).scalar_one()
        with self.assertLogs("parallx.mail", "INFO") as mail:
            alerts.deliver(DSN, transport=LogTransport(), app_url=APP, now=due)
        [digest] = [m for m in mail.output if "not sent: MAIL_TRANSPORT=log" in m]
        self.assertIn("To: free@example.com", digest)
        self.assertIn("Subject: Your Parallx digest: 2 new filings (NVDA)", digest)
        self.assertIn(NEW_8K, digest)
        self.assertIn(NEW_10Q, digest)


if __name__ == "__main__":
    unittest.main()
