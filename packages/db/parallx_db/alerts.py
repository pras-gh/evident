"""Filing alerts: who hears about a new filing, when, and only once.

Tables (migration 0019): `alert_preferences`, `alert_deliveries`,
`alert_emails`, and `filings.news_at` / `filings.fanned_out_at`.

How a filing reaches a person:

1. **News.** The sync worker indexes a filing it found on EDGAR's
   latest-filings feed, or in a catch-up sweep, and in the same transaction
   sets `filings.news_at`. History that a backfill indexes is never news.
2. **Fan-out** (`fan_out`). For each news filing of an alerting form
   (`ALERT_FORMS`), one `alert_deliveries` row per person who has the company
   (`user_company_access`), in the mode their plan gives
   (`plans.entitlements.filing_alerts`): `instant` on Iix and IIx, `digest`
   on Free. Unique per user and filing, so a second run — or a second worker
   at the same moment — queues nobody twice.
3. **Compose.** Each instant delivery becomes an email at once
   (`compose_instant`); digest deliveries wait for the person's digest time and
   go out together (`compose_digests`). What an email says is frozen in
   `alert_emails.payload` when it is composed, so a retry sends the same
   message under the same idempotency key. A delivery is attached to one email,
   under its row lock, and never to another.
4. **Send** (`claim_email`, `record_outcome`, `recover_stale`). An email is
   marked `sending`, and that is committed, before it is handed to the mail
   transport; the outcome is recorded after. When an attempt may have gone out
   — a timeout, a crash mid-send — the email is tried again only through a
   transport that recognises the repeat by its key (Resend, within a day).
   Through any other it is marked `unconfirmed` and never sent again.

Nobody gets a filing twice. The price: after a crash at exactly the wrong
moment, someone may not get it at all — and `unconfirmed` says so.

Plans are read when a delivery is queued and again when it is composed: an
Iix subscription that lapsed in between sends the filing to the digest
instead. Free accounts see the same digest in the app: the home page lists
their companies' filings up to their last digest time, and counts the rest.

Sync functions over a `Session`, like `accounts.py`: the worker calls them
directly, the API through `AsyncSession.run_sync`.
"""
from __future__ import annotations

import os
import secrets
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Collection, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, available_timezones

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index,
                        SmallInteger, String, Text, Time, UniqueConstraint, exists, func,
                        or_, select, text)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, Session, mapped_column

from .accounts import CompanyAccess, entitlements_for
from .ai import Organization, User
from .base import Base, created_at
from .models import Company, Document, EntityMention
from .sec import Filing

MODES = ("instant", "digest")
DELIVERY_STATUSES = ("queued", "emailed", "skipped")
EMAIL_STATUSES = ("queued", "sending", "sent", "failed", "unconfirmed")

DEFAULT_DIGEST_TIME = time(7, 0)
DEFAULT_TIMEZONE = "America/New_York"
#: Two digests are at least this far apart, whatever the settings do: moving
#: the time from 7:00 to 8:00 just after the 7:00 one does not send another.
DIGEST_MIN_GAP = timedelta(hours=20)
#: A digest lists this many filings at most, and says how many more.
DIGEST_LIMIT = 50
#: An email claimed this long ago with no outcome: its sender stopped.
SENDING_STALE = timedelta(minutes=10)
MAX_ATTEMPTS = 6
#: Waits before attempts 2, 3, … after one that certainly did not send.
BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15),
           timedelta(hours=1), timedelta(hours=3))
#: Resend keeps an idempotency key 24 hours; an email that may have gone out is
#: retried under its key only inside this, from when it was composed.
IDEMPOTENCY_WINDOW = timedelta(hours=23)
#: An instant alert not sent within this of the filing's news (email was off,
#: the worker was down) goes in the digest instead: late news is not news, and
#: a backlog arrives as one email, not a burst.
INSTANT_STALE = timedelta(hours=6)
#: Changes listed per filing in an alert; the filing's page has the rest.
CHANGES_LISTED = 3
#: The in-app list reaches back this far.
FEED_DAYS = 30


def _now() -> datetime:
    return datetime.now(timezone.utc)


def alert_forms() -> frozenset[str]:
    """`ALERT_FORMS`: the forms that alert (default 10-K, 10-Q, 8-K, 20-F,
    40-F, 6-K). The worker's log and webhook alerts read the same."""
    raw = os.environ.get("ALERT_FORMS", "10-K,10-Q,8-K,20-F,40-F,6-K")
    return frozenset(f.strip().upper() for f in raw.split(",") if f.strip())


# ------------------------------------------------------------------ tables


class AlertPreference(Base):
    __tablename__ = "alert_preferences"
    __table_args__ = (
        UniqueConstraint("unsubscribe_token", name="uq_alert_preferences_unsubscribe_token"),
        Index("ix_alert_preferences_next_digest_at", "next_digest_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    #: email alerts at all; the in-app list does not depend on it
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    digest_time: Mapped[time] = mapped_column(Time, default=DEFAULT_DIGEST_TIME,
                                              server_default="07:00")
    #: an IANA zone, "Asia/Kolkata"
    timezone: Mapped[str] = mapped_column(String(64), default=DEFAULT_TIMEZONE,
                                          server_default=DEFAULT_TIMEZONE)
    #: in every email's unsubscribe link; turns email alerts off, nothing else
    unsubscribe_token: Mapped[str] = mapped_column(String(64))
    #: when the last digest went out
    last_digest_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    next_digest_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[created_at]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True),
                                                 server_default=text("now()"), onupdate=_now)


class AlertEmail(Base):
    __tablename__ = "alert_emails"
    __table_args__ = (
        UniqueConstraint("key", name="uq_alert_emails_key"),
        CheckConstraint("kind in ('instant','digest')", name="kind"),
        CheckConstraint("status in ('queued','sending','sent','failed','unconfirmed')",
                        name="status"),
        Index("ix_alert_emails_user_id", "user_id"),
        Index("ix_alert_emails_pending", "id",
              postgresql_where=text("status in ('queued','sending')")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(8))
    #: the provider's idempotency key and the Message-ID: one email, one key
    key: Mapped[str] = mapped_column(String(64))
    to_address: Mapped[str] = mapped_column(String(255))
    #: what the email says, frozen when composed (`workers/alerts.py` renders it)
    payload: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(12), default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    #: an attempt ended without knowing whether the email went
    maybe_sent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    #: log | smtp | resend — the transport of the latest attempt
    transport: Mapped[Optional[str]] = mapped_column(String(16))
    provider_id: Mapped[Optional[str]] = mapped_column(String(255))
    error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[created_at]
    claimed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class AlertDelivery(Base):
    __tablename__ = "alert_deliveries"
    __table_args__ = (
        UniqueConstraint("user_id", "filing_id", name="uq_alert_deliveries_user_id_filing_id"),
        CheckConstraint("mode in ('instant','digest')", name="mode"),
        CheckConstraint("status in ('queued','emailed','skipped')", name="status"),
        Index("ix_alert_deliveries_queued", "mode", "user_id",
              postgresql_where=text("status = 'queued'")),
        Index("ix_alert_deliveries_email_id", "email_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    filing_id: Mapped[int] = mapped_column(ForeignKey("filings.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(8), default="queued", server_default="queued")
    #: why it was skipped: alerts_off, no_email, email_unverified
    reason: Mapped[Optional[str]] = mapped_column(String(24))
    email_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("alert_emails.id", ondelete="SET NULL"))
    queued_at: Mapped[created_at]


# -------------------------------------------------------------- schedules


@lru_cache(maxsize=1)
def time_zones() -> frozenset[str]:
    return frozenset(available_timezones())


def valid_timezone(name: str) -> bool:
    return name in time_zones()


def next_digest(after: datetime, at: time, tz: str) -> datetime:
    """The first `at` o'clock in `tz` strictly after `after`, in UTC. On a
    day the clocks skip `at`, the wall time is read in the old offset."""
    zone = ZoneInfo(tz)
    local = after.astimezone(zone)
    for days in range(3):
        when = datetime.combine(local.date() + timedelta(days=days), at,
                                tzinfo=zone).astimezone(timezone.utc)
        if when > after:
            return when
    raise AssertionError("unreachable: a day has a 7:00")


def previous_digest(before: datetime, at: time, tz: str) -> datetime:
    """The last `at` o'clock in `tz` at or before `before`, in UTC."""
    zone = ZoneInfo(tz)
    local = before.astimezone(zone)
    for days in range(3):
        when = datetime.combine(local.date() - timedelta(days=days), at,
                                tzinfo=zone).astimezone(timezone.utc)
        if when <= before:
            return when
    raise AssertionError("unreachable: a day has a 7:00")


def _schedule(p: AlertPreference, now: datetime) -> datetime:
    floor = now
    if p.last_digest_at is not None:
        floor = max(now, p.last_digest_at + DIGEST_MIN_GAP)
    return next_digest(floor, p.digest_time, p.timezone)


# ------------------------------------------------------------ preferences


def new_token() -> str:
    return secrets.token_urlsafe(32)


def ensure_preferences(db: Session, user_ids: Collection[uuid.UUID], *,
                       now: Optional[datetime] = None) -> None:
    """Default settings for those who have none: alerts on, the digest at
    7:00 New York time."""
    if not user_ids:
        return
    now = now or _now()
    first = next_digest(now, DEFAULT_DIGEST_TIME, DEFAULT_TIMEZONE)
    db.execute(insert(AlertPreference).values([
        dict(user_id=u, enabled=True, digest_time=DEFAULT_DIGEST_TIME,
             timezone=DEFAULT_TIMEZONE, unsubscribe_token=new_token(), next_digest_at=first,
             created_at=now, updated_at=now)
        for u in set(user_ids)]).on_conflict_do_nothing(index_elements=["user_id"]))


def preferences(db: Session, user_id: uuid.UUID, *,
                now: Optional[datetime] = None) -> AlertPreference:
    p = db.get(AlertPreference, user_id)
    if p is None:
        ensure_preferences(db, [user_id], now=now)
        p = db.get(AlertPreference, user_id)
    return p


def update_preferences(db: Session, user_id: uuid.UUID, *, enabled: Optional[bool] = None,
                       digest_time: Optional[time] = None, tz: Optional[str] = None,
                       now: Optional[datetime] = None) -> AlertPreference:
    """Changes the settings given; the next digest moves with them. Raises
    ValueError for a time zone that is not an IANA name."""
    now = now or _now()
    if tz is not None and not valid_timezone(tz):
        raise ValueError(f"unknown time zone: {tz}")
    p = preferences(db, user_id, now=now)
    if enabled is not None:
        p.enabled = enabled
    if digest_time is not None:
        p.digest_time = digest_time.replace(second=0, microsecond=0, tzinfo=None)
    if tz is not None:
        p.timezone = tz
    p.next_digest_at = _schedule(p, now)
    p.updated_at = now
    db.flush()
    return p


def set_enabled_by_token(db: Session, token: str, enabled: bool, *,
                         now: Optional[datetime] = None) -> Optional[AlertPreference]:
    """One-click unsubscribe (and its undo): the token in an email turns that
    person's email alerts off or on, and does nothing else. None for a token
    nobody has."""
    if not token or len(token) > 64:
        return None
    p = db.execute(select(AlertPreference).where(AlertPreference.unsubscribe_token == token)
                   .with_for_update()).scalar_one_or_none()
    if p is None:
        return None
    now = now or _now()
    if p.enabled != enabled:
        p.enabled = enabled
        p.next_digest_at = _schedule(p, now)
        p.updated_at = now
    db.flush()
    return p


# ------------------------------------------------------------------ modes


def mode_for(features: dict) -> str:
    """`instant` or `digest`, from a plan's entitlements. Staff, whose features
    are all True, get them as filed; a plan that does not say gets the digest."""
    return "instant" if features.get("filing_alerts") in ("instant", True) else "digest"


def mode_of(db: Session, user_id: uuid.UUID, *, now: Optional[datetime] = None) -> str:
    """What this person's plan gives them now, from `subscriptions`."""
    row = db.execute(select(User.role, Organization.is_internal)
                     .join(Organization, Organization.id == User.organization_id)
                     .where(User.id == user_id)).one()
    staff = row.role == "platform_admin" and row.is_internal
    return mode_for(entitlements_for(db, user_id, staff=staff, now=now).features)


def _skip_reason(p: AlertPreference, email: Optional[str], verified: bool) -> Optional[str]:
    if not p.enabled:
        return "alerts_off"
    if not email:
        return "no_email"
    if not verified:
        # an address nobody proved is theirs is not sent mail
        return "email_unverified"
    return None


# ---------------------------------------------------------------- fan-out


@dataclass
class FanOut:
    filings: int = 0
    instant: int = 0
    digest: int = 0
    skipped: int = 0


def fan_out(db: Session, *, forms: Optional[Collection[str]] = None,
            now: Optional[datetime] = None, limit: int = 500) -> FanOut:
    """Queues a delivery per person who has the company, for each filing found
    as news and not handed out yet. Filings of forms that do not alert are
    marked done and queue nothing."""
    now = now or _now()
    wanted = {f.upper() for f in (forms if forms is not None else alert_forms())}
    out = FanOut()
    filings = db.execute(
        select(Filing).where(Filing.news_at.is_not(None), Filing.fanned_out_at.is_(None))
        .order_by(Filing.news_at, Filing.id).limit(limit)
        .with_for_update(skip_locked=True)).scalars().all()
    modes: dict[uuid.UUID, str] = {}
    for f in filings:
        f.fanned_out_at = now
        out.filings += 1
        if f.form_type.upper() not in wanted:
            continue
        people = db.execute(
            select(User.id, User.email, User.email_verified)
            .join(CompanyAccess, CompanyAccess.user_id == User.id)
            .where(CompanyAccess.company_id == f.company_id,
                   CompanyAccess.status.in_(("pending", "active")))).all()
        if not people:
            continue
        ids = [p.id for p in people]
        ensure_preferences(db, ids, now=now)
        prefs = {p.user_id: p for p in db.execute(
            select(AlertPreference).where(AlertPreference.user_id.in_(ids))).scalars()}
        rows = []
        for person in people:
            if person.id not in modes:
                modes[person.id] = mode_of(db, person.id, now=now)
            reason = _skip_reason(prefs[person.id], person.email, person.email_verified)
            rows.append(dict(user_id=person.id, filing_id=f.id, mode=modes[person.id],
                             status="skipped" if reason else "queued", reason=reason,
                             queued_at=now))
        for mode, status in db.execute(
                insert(AlertDelivery).values(rows)
                .on_conflict_do_nothing(constraint="uq_alert_deliveries_user_id_filing_id")
                .returning(AlertDelivery.mode, AlertDelivery.status)).all():
            if status == "skipped":
                out.skipped += 1
            elif mode == "instant":
                out.instant += 1
            else:
                out.digest += 1
    db.flush()
    return out


# --------------------------------------------------------- what a filing is


def _utc(when: datetime) -> str:
    """ISO 8601 in UTC, whatever zone the database session hands times back in."""
    return when.astimezone(timezone.utc).isoformat()


def _et_label(when: datetime) -> str:
    from parallx_parser.market import ET
    et = when.astimezone(ET)
    hour = et.hour % 12 or 12
    return f"{et:%a} {et.day} {et:%b %Y}, {hour}:{et:%M} {'a.m.' if et.hour < 12 else 'p.m.'} ET"


def evidence_url(app_url: str, chunk_id: int, paragraph_id: Optional[str],
                 entity: Optional[str]) -> str:
    """The evidence viewer at a citation, as the web app links it
    (apps/web/lib/cite.ts)."""
    q = {"cite": f"{chunk_id}:{paragraph_id}" if paragraph_id else str(chunk_id)}
    if entity:
        q["entity"] = entity
    return f"{app_url}/evidence/{chunk_id}?{urlencode(q)}"


#: the order changes are listed in: what is new before what grew or shrank
_KIND_ORDER = {"newly_disclosed": 0, "no_longer_disclosed": 1, "expanded": 2,
               "narrowed": 3, "disclosed_again": 4}


def changes_for(db: Session, filing: Filing, company: Company, *, app_url: str,
                limit: Optional[int] = CHANGES_LISTED,
                timelines: Optional[dict] = None) -> dict:
    """What changed in `filing` against the previous filing of its form, as far
    as Parallx can cite it: each change with the paragraph that shows it, from
    the timeline engine. Without a citable change there are no items, and
    `note` says why in Parallx's own terms — never a claim about the filing.

    `status`: changes | no_changes | baseline | not_compared | not_read |
    not_extracted."""
    from parallx_graph.timeline import PERIODIC_FORMS

    form = filing.form_type
    if form not in PERIODIC_FORMS:
        compares = ("Parallx compares annual and quarterly reports with the previous one "
                    "of the same form")
        if form.startswith(("8-K", "6-K")):
            article = "An" if form.startswith("8") else "A"
            why = f"{compares}. {article} {form} reports an event, so there is nothing to " \
                  "compare it with."
        elif form.endswith("/A"):
            why = f"{compares}; amendments are not compared."
        else:
            why = f"{compares}; it does not compare a {form}."
        return {"status": "not_compared", "items": [], "more": 0, "note": why}
    document_id = db.execute(select(Document.id).where(
        Document.accession == filing.accession)).scalar()
    if document_id is None:
        return {"status": "not_read", "items": [], "more": 0,
                "note": "Parallx hasn't read this filing yet, so it has no changes to cite. "
                        "Once it has, they are listed with the filing in Parallx."}
    if not db.execute(select(exists().where(EntityMention.document_id == document_id))).scalar():
        return {"status": "not_extracted", "items": [], "more": 0,
                "note": "Parallx has this filing's text but hasn't extracted what it says, "
                        "so it has no changes to cite yet."}
    from .timeline import load_timeline
    cache = timelines if timelines is not None else {}
    if company.id not in cache:
        cache[company.id] = load_timeline(db, company.id)
    timeline = cache[company.id]
    if timeline.coverage.get(filing.accession) == "baseline":
        return {"status": "baseline", "items": [], "more": 0,
                "note": f"The first {form} Parallx has for {company.ticker}, so there is "
                        "nothing earlier to compare it with."}
    events = sorted(
        (e for e in timeline.events
         if e.filing.accession == filing.accession and e.topic is not None
         and e.evidence is not None and e.evidence.chunk_id is not None and e.evidence.quote),
        key=lambda e: (_KIND_ORDER.get(e.kind, 9), -(e.paragraphs or e.previous_paragraphs or 0),
                       e.topic.name))
    items = [{
        "kind": e.kind, "title": e.title, "summary": e.summary, "topic": e.topic.name,
        "quote": _clip(e.evidence.quote), "page": e.evidence.page,
        "compared_with": e.compared_with.label if e.compared_with else None,
        "evidence_url": evidence_url(app_url, e.evidence.chunk_id, e.evidence.paragraph_id,
                                     e.topic.slug),
    } for e in events]
    shown = items if limit is None else items[:limit]
    if not items:
        return {"status": "no_changes", "items": [], "more": 0,
                "note": f"Compared with the previous {form}: no change Parallx can cite."}
    return {"status": "changes", "items": shown, "more": len(items) - len(shown), "note": None}


def _clip(quote: str, n: int = 320) -> str:
    quote = " ".join(quote.split())
    return quote if len(quote) <= n else quote[:n - 1].rsplit(" ", 1)[0] + "…"


def filing_item(db: Session, filing: Filing, company: Company, *, app_url: str,
                changes: bool = True, limit: Optional[int] = CHANGES_LISTED,
                timelines: Optional[dict] = None) -> dict:
    """A filing as an alert states it — what was filed, when EDGAR accepted
    it, the trading session that was, and links — as plain JSON. The email,
    the in-app list and the filing's page all show this."""
    from parallx_parser import edgar
    from parallx_parser import forms as forms_
    from parallx_parser.market import session_at

    s = session_at(filing.accepted_at)
    return {
        "accession": filing.accession, "ticker": company.ticker, "company": company.name,
        "cik": company.cik, "form_type": filing.form_type,
        "form_name": forms_.FORM_NAMES.get(filing.form_type, "filing"),
        "about": forms_.about(filing.form_type, filing.items, filing.report_date),
        "items": [i.strip() for i in (filing.items or "").split(",") if i.strip()],
        "report_date": filing.report_date.isoformat() if filing.report_date else None,
        "accepted_at": _utc(filing.accepted_at),
        "accepted_label": _et_label(filing.accepted_at),
        "session": {"kind": s.kind, "label": s.label,
                    "trade_date": s.trade_date.isoformat() if s.trade_date else None},
        "url": f"{app_url}/filings/{filing.accession}",
        "edgar_url": edgar.public_url(company.cik, filing.accession),
        "changes": (changes_for(db, filing, company, app_url=app_url, limit=limit,
                                timelines=timelines) if changes else None),
    }


def _links(app_url: str, p: AlertPreference) -> dict:
    token = urlencode({"token": p.unsubscribe_token})
    return {"app": app_url, "settings": f"{app_url}/account#alerts",
            # a page that unsubscribes in one click, and offers to undo it
            "unsubscribe": f"{app_url}/unsubscribe?{token}",
            # RFC 8058: the mail client POSTs here, through the app's /api proxy
            "unsubscribe_post": f"{app_url}/api/alerts/unsubscribe?{token}"}


def _email_key(kind: str) -> str:
    return f"parallx-{kind}-{uuid.uuid4().hex}"


# ---------------------------------------------------------------- compose


def compose_instant(db: Session, *, app_url: str, now: Optional[datetime] = None,
                    limit: int = 200) -> list[int]:
    """One email per queued instant delivery; the email ids. A person whose
    plan no longer gives instant alerts, or a filing whose news is older than
    `INSTANT_STALE`, has the filing moved to the digest."""
    now = now or _now()
    rows = db.execute(
        select(AlertDelivery).where(AlertDelivery.status == "queued",
                                    AlertDelivery.mode == "instant")
        .order_by(AlertDelivery.id).limit(limit)
        .with_for_update(skip_locked=True)).scalars().all()
    modes: dict[uuid.UUID, str] = {}
    timelines: dict = {}
    emails: list[int] = []
    for d in rows:
        if d.user_id not in modes:
            modes[d.user_id] = mode_of(db, d.user_id, now=now)
        filing, company = db.execute(
            select(Filing, Company).join(Company, Company.id == Filing.company_id)
            .where(Filing.id == d.filing_id)).one()
        if modes[d.user_id] != "instant" or (
                filing.news_at is not None and now - filing.news_at > INSTANT_STALE):
            d.mode = "digest"
            continue
        user = db.get(User, d.user_id)
        p = preferences(db, d.user_id, now=now)
        if reason := _skip_reason(p, user.email, user.email_verified):
            d.status, d.reason = "skipped", reason
            continue
        email = AlertEmail(
            user_id=d.user_id, kind="instant", key=_email_key("alert"), to_address=user.email,
            status="queued", created_at=now,
            payload={"kind": "instant", "links": _links(app_url, p),
                     "filings": [filing_item(db, filing, company, app_url=app_url,
                                             timelines=timelines)]})
        db.add(email)
        db.flush()
        d.status, d.email_id = "emailed", email.id
        emails.append(email.id)
    db.flush()
    return emails


def compose_digests(db: Session, *, app_url: str, now: Optional[datetime] = None,
                    limit: int = 200) -> list[int]:
    """The digests that are due: for each person whose digest time has come,
    one email with every filing queued for it since the last. Nothing queued,
    no email. Either way the next digest is scheduled."""
    now = now or _now()
    due = db.execute(
        select(AlertPreference).where(AlertPreference.next_digest_at <= now)
        .order_by(AlertPreference.next_digest_at).limit(limit)
        .with_for_update(skip_locked=True)).scalars().all()
    timelines: dict = {}
    emails: list[int] = []
    for p in due:
        user = db.get(User, p.user_id)
        rows = db.execute(
            select(AlertDelivery, Filing, Company)
            .join(Filing, Filing.id == AlertDelivery.filing_id)
            .join(Company, Company.id == Filing.company_id)
            .where(AlertDelivery.user_id == p.user_id, AlertDelivery.status == "queued",
                   AlertDelivery.mode == "digest")
            .order_by(Filing.accepted_at.desc(), Filing.id.desc())
            .with_for_update(of=AlertDelivery)).all()
        reason = _skip_reason(p, user.email, user.email_verified)
        if rows and reason:
            for d, _, _ in rows:
                d.status, d.reason = "skipped", reason
        elif rows:
            email = AlertEmail(
                user_id=p.user_id, kind="digest", key=_email_key("digest"),
                to_address=user.email, status="queued", created_at=now,
                payload={
                    "kind": "digest", "links": _links(app_url, p),
                    "since": _utc(p.last_digest_at) if p.last_digest_at else None,
                    "digest": {"time": p.digest_time.strftime("%H:%M"), "timezone": p.timezone},
                    "filings": [filing_item(db, f, c, app_url=app_url, timelines=timelines)
                                for _, f, c in rows[:DIGEST_LIMIT]],
                    "more": max(0, len(rows) - DIGEST_LIMIT),
                })
            db.add(email)
            db.flush()
            for d, _, _ in rows:
                d.status, d.email_id = "emailed", email.id
            p.last_digest_at = now
            emails.append(email.id)
        p.next_digest_at = _schedule(p, now)
    db.flush()
    return emails


# ------------------------------------------------------------------- send


@dataclass(frozen=True)
class Outcome:
    #: sent | retry (certainly not sent) | failed (not sent; trying again won't
    #: help) | unknown (may have been sent)
    result: str
    provider_id: Optional[str] = None
    error: Optional[str] = None


def _may_try(e: AlertEmail, *, transport: str, idempotent: bool, now: datetime) -> bool:
    """Whether another attempt cannot repeat one that went out: none may have,
    or the same transport will recognise the repeat by its key, in time."""
    if not e.maybe_sent:
        return True
    return (idempotent and e.transport == transport
            and now - e.created_at < IDEMPOTENCY_WINDOW)


def claim_email(db: Session, *, transport: str, idempotent: bool,
                now: Optional[datetime] = None) -> Optional[AlertEmail]:
    """The next email due, marked `sending`. Commit before sending it: that
    commit is what stops anyone sending it again."""
    now = now or _now()
    while True:
        e = db.execute(
            select(AlertEmail).where(AlertEmail.status == "queued",
                                     or_(AlertEmail.next_attempt_at.is_(None),
                                         AlertEmail.next_attempt_at <= now))
            .order_by(AlertEmail.id).limit(1)
            .with_for_update(skip_locked=True)).scalar_one_or_none()
        if e is None:
            return None
        if not _may_try(e, transport=transport, idempotent=idempotent, now=now):
            e.status = "unconfirmed"
            e.error = "an earlier attempt may have gone out, and a resend could repeat it"
            db.flush()
            continue
        e.status, e.claimed_at, e.transport = "sending", now, transport
        e.attempts += 1
        db.flush()
        return e


def record_outcome(db: Session, email_id: int, outcome: Outcome, *, transport: str,
                   idempotent: bool, now: Optional[datetime] = None) -> str:
    """What became of an attempt; the email's status after it."""
    now = now or _now()
    e = db.execute(select(AlertEmail).where(AlertEmail.id == email_id)
                   .with_for_update()).scalar_one()
    if e.status != "sending":
        return e.status                     # settled already
    e.error = outcome.error
    if outcome.result == "sent":
        e.status, e.sent_at, e.provider_id, e.error = "sent", now, outcome.provider_id, None
    elif outcome.result == "failed":
        e.status = "failed"
    else:
        if outcome.result != "retry":
            e.maybe_sent = True
        if e.attempts >= MAX_ATTEMPTS:
            e.status = "unconfirmed" if e.maybe_sent else "failed"
        elif _may_try(e, transport=transport, idempotent=idempotent, now=now):
            e.status = "queued"
            e.next_attempt_at = now + BACKOFF[min(e.attempts, len(BACKOFF)) - 1]
        else:
            e.status = "unconfirmed"
    db.flush()
    return e.status


def recover_stale(db: Session, *, transport: str, idempotent: bool,
                  now: Optional[datetime] = None) -> int:
    """Emails left `sending` by a sender that stopped. It may have sent them:
    they go again only where the transport recognises a repeat; the rest are
    `unconfirmed`. Returns how many were found."""
    now = now or _now()
    stale = db.execute(
        select(AlertEmail).where(AlertEmail.status == "sending",
                                 AlertEmail.claimed_at < now - SENDING_STALE)
        .with_for_update(skip_locked=True)).scalars().all()
    for e in stale:
        e.maybe_sent = True
        if e.attempts < MAX_ATTEMPTS and _may_try(e, transport=transport,
                                                  idempotent=idempotent, now=now):
            e.status = "queued"
            e.error = "the sender stopped mid-send; trying again under the same key"
        else:
            e.status = "unconfirmed"
            e.error = "the sender stopped before it knew whether this email went; not resent"
    db.flush()
    return len(stale)


# ------------------------------------------------------------ in the app


def feed(db: Session, user_id: uuid.UUID, *, app_url: str, mode: str,
         now: Optional[datetime] = None, limit: int = 20) -> dict:
    """Recent filings by the companies a person has, newest first: what the
    home page lists. On the digest, filings accepted after their last digest
    time are held for the next one — counted, not listed."""
    now = now or _now()
    p = preferences(db, user_id, now=now)
    theirs = select(CompanyAccess.company_id).where(
        CompanyAccess.user_id == user_id, CompanyAccess.status.in_(("pending", "active")))
    where = [Filing.company_id.in_(theirs), Filing.form_type.in_(alert_forms()),
             Filing.accepted_at >= now - timedelta(days=FEED_DAYS)]
    cutoff = held = nxt = None
    if mode == "digest":
        cutoff = previous_digest(now, p.digest_time, p.timezone)
        if p.last_digest_at is not None and p.last_digest_at > cutoff:
            cutoff = p.last_digest_at       # a digest went out since, at an earlier time
        held = db.execute(select(func.count()).select_from(Filing)
                          .where(*where, Filing.accepted_at > cutoff)).scalar_one()
        where.append(Filing.accepted_at <= cutoff)
        # as scheduled: two digests are never closer than DIGEST_MIN_GAP
        nxt = p.next_digest_at if p.next_digest_at > now else \
            next_digest(now, p.digest_time, p.timezone)
    rows = db.execute(select(Filing, Company).join(Company, Company.id == Filing.company_id)
                      .where(*where).order_by(Filing.accepted_at.desc(), Filing.id.desc())
                      .limit(limit)).all()
    return {
        "mode": mode,
        "items": [filing_item(db, f, c, app_url=app_url, changes=False) for f, c in rows],
        "held": held,
        "listed_until": _utc(cutoff) if cutoff else None,
        "next_digest_at": _utc(nxt) if nxt else None,
        "digest_time": p.digest_time.strftime("%H:%M"), "timezone": p.timezone,
        "companies": db.execute(select(func.count()).select_from(theirs.subquery())).scalar_one(),
    }


def delivery_counts(db: Session, user_id: uuid.UUID, *, since: Optional[date] = None) -> dict:
    """Emails sent to this person, by kind — for their settings page."""
    stmt = (select(AlertEmail.kind, func.count()).where(AlertEmail.user_id == user_id,
                                                        AlertEmail.status == "sent")
            .group_by(AlertEmail.kind))
    if since is not None:
        stmt = stmt.where(AlertEmail.sent_at >= since)
    return {k: n for k, n in db.execute(stmt).all()}
