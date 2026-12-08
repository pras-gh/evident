"""Sync worker — the S&P 500 from EDGAR's APIs, kept current.

    python -m workers.sync_worker watch               # run forever; this is the one to run
    python -m workers.sync_worker backfill [--limit N] [--documents N]
    python -m workers.sync_worker poll                # one look at what was just filed
    python -m workers.sync_worker sweep --since 2026-11-20T00:00:00+00:00
    python -m workers.sync_worker deliver             # alerts due: hand out, compose, send
    python -m workers.sync_worker status

Where each thing comes from:

| what                      | from                                    | when                     |
| ------------------------- | --------------------------------------- | ------------------------ |
| a company's filing list   | Submissions API                         | backfill; when it files  |
| financial statements      | Company Facts API                       | backfill; on a 10-K/10-Q |
| what was just filed       | the latest-filings feed (RSS), polled   | every minute (`poll_every`) |
| a filing's text           | EDGAR Archives (HTML)                   | on demand                |
| history, for backtesting  | the nightly bulk ZIPs                   | `tools/sec_bulk.py`      |

A filing's text is downloaded when someone asks for it — a search naming the
company — not for all 500 up front: parsing and embedding every annual report
would take days of embedding quota for companies nobody has asked about.
Once a company's filings are loaded, its new 10-Ks and 10-Qs are downloaded
as they are filed, so what people use stays current.

The companies watched are the S&P 500 (`config/sp500.csv`) and every other
company someone has researched (`user_company_access`): a person's alerts
cover the companies they have, whatever index those are in.

`watch` does, in this order of priority, round and round:

1. **Poll.** Every minute while EDGAR accepts filings (6 a.m.–10 p.m. ET,
   weekdays), every `POLL_EVERY` (10 minutes) otherwise: the feed for each
   watched form (`feed_forms`: 10-K, 10-Q, 8-K and whatever else alerts), one
   request each, says what every company filed lately. For
   each watched company with a filing not indexed yet: its filing list from
   the Submissions API, then — before anything slower — the alerts
   (`workers/alerts.py`): a log line, the webhook, and email to the people
   who have the company. Then its statements from Company Facts if a 10-K or
   10-Q is new, and the new filing's text queued for download if the
   company's filings are loaded.
2. **Deliver.** Every minute: digests whose time has come, and emails to try
   again (`workers/alerts.deliver`).
3. **Download.** One queued filing (`company_fetches`, source `watch`) per
   turn, so a long download never holds up the next poll.
4. **Embed.** Chunks without a vector, newest filing first. A rate limit or
   spent quota pauses this with a growing wait.
5. **Backfill.** A watched company never indexed: its filing list and its
   statements, two requests, one company per turn. All 500 take minutes.

Every request to EDGAR names `SEC_USER_AGENT` and is paced to under 10 a
second (`parallx_parser.edgar`); a poll is one per form, six by default.

When the last good poll is older than `CATCHUP_AFTER` (a laptop asleep, a
deploy), the feed may not reach back far enough: the worker sweeps first,
reading each company's filing list for anything accepted since.

No AI extraction here: memory cards and timelines cost about a dollar a 10-K.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import signal
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert

from parallx_db import (FETCH_ACTIVE, Company, CompanyAccess, CompanyFetch, Document,
                        Filing, SyncRun, session_scope)
from parallx_db.repositories import upsert_company
from parallx_db.sec import INDEX_FORMS, store_facts, store_filings
from parallx_parser import edgar
from parallx_parser.facts import PERIODIC, facts as framed_facts
from parallx_parser.market import ET
from parallx_parser.universe import Tracked, load

from workers import alerts
from workers.fetch_worker import ANNUAL_FORMS

log = logging.getLogger("parallx.sync_worker")

#: Forms polled for on the feed, with whatever else alerts (`feed_forms`).
#: 8-Ks are indexed and alerted on, but their text is not downloaded: the
#: primary document is a cover page, and what they say is in exhibits this
#: pipeline does not read yet.
WATCH_FORMS = ("10-K", "10-Q", "8-K")
#: New filings of these are downloaded for companies whose filings are loaded.
DOWNLOAD_FORMS = frozenset({"10-K", "10-Q", "20-F", "40-F"})
#: The feed is read this often while EDGAR accepts filings...
FAST_POLL = timedelta(minutes=1)
#: ...from 6 a.m. to 10 p.m. ET on weekdays...
FILING_HOURS = range(6, 22)
#: ...and this often otherwise.
POLL_EVERY = timedelta(minutes=10)
#: Between polls, alerts are composed and sent this often: digests come due,
#: and an email that could not be sent is tried again.
DELIVER_EVERY = timedelta(minutes=1)
#: Away longer than this, and the feed may not reach back far enough: sweep.
CATCHUP_AFTER = timedelta(hours=2)
#: How far a feed read or a sweep reaches back past the last good poll.
OVERLAP = timedelta(hours=1)
#: Feed pages read per form per poll at most (100 filings a page).
MAX_PAGES = 10
#: A fetch running longer than this died with its process.
STALE_AFTER = timedelta(minutes=20)
#: A company that could not be indexed is tried again after this.
INDEX_RETRY = timedelta(hours=6)
#: A new filing whose download failed is tried this many times, a poll apart.
DOWNLOAD_ATTEMPTS = 3
#: Only filings accepted this recently alert; older ones found on a first
#: indexing or a long catch-up are history, not news.
ALERT_WINDOW = timedelta(days=2)
#: Chunks embedded per pass of the loop, so a due poll waits for one pass.
EMBED_PASS = 512
EMBED_BACKOFF = (timedelta(minutes=2), timedelta(hours=1))

#: Indexed first: the companies people ask about most. Order only.
FIRST = ("AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "AVGO", "TSLA", "BRK-B",
         "JPM", "LLY", "V", "WMT", "XOM", "UNH", "MA", "NFLX", "COST", "ORCL", "AMD")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def poll_every(now: datetime) -> timedelta:
    """How long until the next look at the feed: `FAST_POLL` in EDGAR's
    filing hours; outside them, when almost nothing is filed, `POLL_EVERY`,
    cut short so that a look falls on the hours' start (6:00 a.m., not 6:08)."""
    et = now.astimezone(ET)
    if et.weekday() < 5 and et.hour in FILING_HOURS:
        return FAST_POLL
    day = et.date() + timedelta(days=0 if et.hour < FILING_HOURS.start else 1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    opens = datetime(day.year, day.month, day.day, FILING_HOURS.start, tzinfo=ET)
    # in UTC: a difference of two New York times ignores a clock change between them
    return min(POLL_EVERY, opens.astimezone(timezone.utc) - now.astimezone(timezone.utc))


def watched(url: str | None, universe: list[Tracked] | None = None) -> list[Tracked]:
    """The companies to watch: the tracked universe, and every company someone
    has researched outside it — their alerts cover those too."""
    universe = load() if universe is None else universe
    known = {t.cik for t in universe}
    with session_scope(url) as db:
        rows = db.execute(
            select(Company.cik, Company.name, Company.ticker)
            .join(CompanyAccess, CompanyAccess.company_id == Company.id)
            .where(CompanyAccess.status.in_(("pending", "active")), Company.cik.is_not(None))
            .distinct()).all()
    extra = {r.cik: Tracked(cik=r.cik, name=r.name or r.ticker, tickers=(r.ticker,))
             for r in rows if r.cik not in known and r.ticker}
    return universe + sorted(extra.values(), key=lambda t: t.ticker)


def _ranked(companies: list[Tracked]) -> list[Tracked]:
    rank = {tk: i for i, tk in enumerate(FIRST)}
    return sorted(companies, key=lambda t: min(rank.get(tk, len(rank)) for tk in t.tickers))


# --------------------------------------------------------- one company


@dataclass
class Refreshed:
    ticker: str
    new: list[str] = field(default_factory=list)          # accessions indexed now
    facts: int = 0                                         # fact rows written
    fetched: list[str] = field(default_factory=list)      # filings downloaded
    alerted: list[str] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)       # downloads left to the loop


@dataclass
class Indexed:
    """One company's filing list, read and stored: what `complete` needs to
    finish the refresh after the alerts have gone."""
    t: Tracked
    out: Refreshed
    company_id: int
    need_facts: bool
    loaded: bool
    #: accession → row, for every filing indexed now
    new_rows: dict = field(default_factory=dict)
    #: ...of those, the ones that are news, not history: downloaded if loaded
    news: dict = field(default_factory=dict)
    #: ...and of those, accepted since `alert_since`: alerted
    alertable: dict = field(default_factory=dict)


def index(url: str | None, t: Tracked, *, history: bool = False, pages=None,
          submission: dict | None = None, alert_since: datetime | None = None,
          just_filed: set[str] | None = None) -> Indexed:
    """A company's filing list from the Submissions API, stored. A new filing
    accepted since `alert_since` is marked news (`filings.news_at`) in the
    same transaction that indexes it, so none is indexed and then forgotten.

    A company's first indexing adds its whole recent history, which is not
    news: nothing alerts or downloads then, except what the feed just listed
    (`just_filed`)."""
    submission = submission or edgar.fetch_submission(t.cik)
    rows = edgar.filing_rows(submission["filings"]["recent"])
    if history:
        for page in submission["filings"].get("files") or []:
            rows += edgar.filing_rows((pages or edgar.fetch_submission_page)(page["name"]))
    listed = submission.get("tickers") or list(t.tickers)
    with session_scope(url) as db:
        company = upsert_company(db, cik=t.cik, name=submission.get("name") or t.name,
                                 ticker=listed[0], sic=submission.get("sic"))
        company_id, first = company.id, company.filings_indexed_at is None
        new = store_filings(db, company_id, rows)
        company.filings_indexed_at = _now()
        need_facts = company.facts_loaded_at is None
        loaded = db.execute(select(Document.id).where(Document.company_id == company_id)
                            .limit(1)).first() is not None
        fresh = set(new)
        new_rows = {r["accession"]: r for r in rows if r["accession"] in fresh}
        news = {acc: r for acc, r in new_rows.items()
                if not first or acc in (just_filed or set())}
        alertable = ({acc: r for acc, r in news.items() if r["published_at"] >= alert_since}
                     if alert_since is not None else {})
        if alertable:
            db.query(Filing).filter(Filing.accession.in_(list(alertable)),
                                    Filing.news_at.is_(None)).update(
                {Filing.news_at: _now()}, synchronize_session=False)
    return Indexed(t, Refreshed(listed[0], new=new), company_id, need_facts, loaded,
                   new_rows, news, alertable)


def announce(url: str | None, ix: Indexed) -> list[str]:
    """The log line, and the webhook's message when one is set, for each new
    filing that is news. People are emailed from `filings.news_at`, by
    `alerts.deliver`."""
    if not ix.alertable:
        return []
    ix.out.alerted = alerts.send([
        alerts.NewFiling(ticker=ix.out.ticker, company=ix.t.name, cik=ix.t.cik, accession=acc,
                         form_type=r["form_type"], accepted_at=r["published_at"],
                         report_date=_date(r.get("report_date")), items=r.get("items"),
                         primary_document=r.get("primary_document"))
        for acc, r in ix.alertable.items()])
    if ix.out.alerted:
        with session_scope(url) as db:
            db.query(Filing).filter(Filing.accession.in_(ix.out.alerted)).update(
                {Filing.alerted_at: _now()}, synchronize_session=False)
    return ix.out.alerted


def complete(url: str | None, ix: Indexed, *, facts_payload: dict | None = None,
             download: bool = True, queue: bool = False) -> Refreshed:
    """The slower half of a refresh: the statements (Company Facts) when a
    periodic report is new or none are loaded, and the text of a new
    10-K/10-Q when the company's filings are loaded — downloaded now, or with
    `queue` left in `company_fetches` for the watch loop."""
    if ix.need_facts or facts_payload is not None or any(
            r["form_type"] in PERIODIC for r in ix.new_rows.values()):
        ix.out.facts = load_facts(url, ix.t.cik, ix.company_id, payload=facts_payload)
    if download and ix.loaded:
        for acc, r in sorted(ix.news.items(), key=lambda kv: kv[1]["published_at"]):
            if r["form_type"] not in DOWNLOAD_FORMS:
                continue
            if queue:
                if claim(url, ix.t, source="watch", accession=acc) is not None:
                    ix.out.queued.append(acc)
            elif fetch(url, ix.t, source="watch", accession=acc, render=True) == "done":
                ix.out.fetched.append(acc)
    return ix.out


def refresh(url: str | None, t: Tracked, *, history: bool = False, pages=None,
            submission: dict | None = None, facts_payload: dict | None = None,
            alert_since: datetime | None = None, download: bool = True,
            just_filed: set[str] | None = None) -> Refreshed:
    """Brings one company up to date with EDGAR: its filing list (`index`),
    the alerts for new filings accepted since `alert_since` (`announce`), its
    statements and the text of a new 10-K/10-Q (`complete`).

    `history` adds the filings older than the ~1,000 recent ones, from the
    submission's older pages (read by `pages`, name → page; the API by
    default). `submission`, `facts_payload` and `pages` stand in for the API:
    the bulk loader passes what it read from the ZIPs."""
    ix = index(url, t, history=history, pages=pages, submission=submission,
               alert_since=alert_since, just_filed=just_filed)
    announce(url, ix)
    return complete(url, ix, facts_payload=facts_payload, download=download)


def _date(v):
    from datetime import date
    return date.fromisoformat(v) if isinstance(v, str) and v else None


def load_facts(url: str | None, cik: str, company_id: int, *,
               payload: dict | None = None) -> int:
    """The company's statements from Company Facts; fact rows written. A
    company with no XBRL facts (404) has none, and is marked loaded."""
    try:
        payload = payload if payload is not None else edgar.fetch_company_facts(cik)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        payload = {}
    rows = [dataclasses.asdict(f) for f in framed_facts(payload)]
    with session_scope(url) as db:
        written = store_facts(db, company_id, rows)
        db.get(Company, company_id).facts_loaded_at = _now()
    return written


# ---------------------------------------------------- downloads (on demand)


def claim(url: str | None, t: Tracked, *, source: str,
          accession: str | None = None) -> int | None:
    """A queued `company_fetches` row for `t`, or None when a fetch of that
    company is under way already (a search's, or another worker's). A row
    left running by a process that died is failed, and the claim retried."""
    for _ in range(2):
        with session_scope(url) as db:
            fid = db.execute(
                insert(CompanyFetch).values(
                    cik=t.cik, ticker=t.ticker, name=t.name, status="queued",
                    source=source, accession=accession)
                .on_conflict_do_nothing(index_elements=["cik"],
                                        index_where=text("status in ('queued','running')"))
                .returning(CompanyFetch.id)).scalar_one_or_none()
            if fid is not None:
                return fid
            active = db.execute(select(CompanyFetch).where(
                CompanyFetch.cik == t.cik,
                CompanyFetch.status.in_(FETCH_ACTIVE))).scalar_one_or_none()
            if active is None:
                continue                      # it finished between the two statements
            if _now() - (active.started_at or active.requested_at) < STALE_AFTER:
                return None
            active.status, active.error, active.finished_at = (
                "failed", "stopped without finishing", _now())
    return None


def fetch(url: str | None, t: Tracked, *, source: str, accession: str | None = None,
          render: bool = False) -> str | None:
    """Claim and carry out one download, in this process: the filing named,
    else the latest annual report. Its status, or None when the company was
    being fetched already. Embedded later, by the loop."""
    from workers import fetch_worker
    fid = claim(url, t, source=source, accession=accession)
    if fid is None:
        return None
    return fetch_worker.run(fid, url=url, render=render, embed=False)


def retry_downloads(url: str | None, tracked: dict[str, Tracked], *,
                    queue: bool = False) -> list[str]:
    """New 10-Ks/10-Qs of loaded companies whose download failed lately,
    tried again — up to `DOWNLOAD_ATTEMPTS` times in all. With `queue`, left
    in `company_fetches` for the watch loop rather than downloaded now."""
    with session_scope(url) as db:
        rows = db.execute(
            select(CompanyFetch.cik, CompanyFetch.accession, func.count())
            .where(CompanyFetch.source == "watch", CompanyFetch.status == "failed",
                   CompanyFetch.accession.is_not(None),
                   CompanyFetch.requested_at > _now() - timedelta(days=1),
                   ~select(Document.id).where(
                       Document.accession == CompanyFetch.accession).exists())
            .group_by(CompanyFetch.cik, CompanyFetch.accession)).all()
    done = []
    for cik, acc, n in rows:
        if cik not in tracked or n >= DOWNLOAD_ATTEMPTS:
            continue
        if queue:
            claim(url, tracked[cik], source="watch", accession=acc)
        elif fetch(url, tracked[cik], source="watch", accession=acc, render=True) == "done":
            done.append(acc)
    return done


def run_queued_download(url: str | None) -> str | None:
    """The oldest download the watch loop queued, carried out; its status, or
    None when nothing is queued."""
    from workers import fetch_worker
    with session_scope(url) as db:
        fid = db.execute(select(CompanyFetch.id).where(
            CompanyFetch.status == "queued", CompanyFetch.source == "watch")
            .order_by(CompanyFetch.requested_at, CompanyFetch.id).limit(1)).scalar()
    if fid is None:
        return None
    return fetch_worker.run(fid, url=url, render=True, embed=False)


# ---------------------------------------------------------------- backfill


def backfill_queue(url: str | None, universe: list[Tracked], *,
                   failed: dict[str, datetime] | None = None) -> list[Tracked]:
    """Tracked companies whose filing list or statements were never read;
    leaving out any that failed within `INDEX_RETRY`."""
    with session_scope(url) as db:
        done = set(db.execute(select(Company.cik).where(
            Company.filings_indexed_at.is_not(None),
            Company.facts_loaded_at.is_not(None))).scalars())
    cutoff = _now() - INDEX_RETRY
    return _ranked([t for t in universe if t.cik not in done
                    and (failed or {}).get(t.cik, cutoff) <= cutoff])


def backfill(url: str | None, universe: list[Tracked], *, limit: int | None = None,
             documents: int = 0) -> dict[str, int]:
    """Indexes every tracked company not indexed yet (filing list and
    statements), and downloads the latest annual report of the first
    `documents` of them, for a demo that should not wait on a search."""
    out = {"indexed": 0, "failed": 0, "documents": 0}
    for t in backfill_queue(url, universe)[:limit]:
        try:
            refresh(url, t)
            out["indexed"] += 1
        except Exception as exc:
            log.warning("backfill: %s: %s", t.ticker, str(exc)[:200])
            out["failed"] += 1
    if documents:
        with session_scope(url) as db:
            loaded = set(db.execute(
                select(Company.cik).join(Document, Document.company_id == Company.id)
                .where(Document.form_type.in_(ANNUAL_FORMS))).scalars())
        for t in [t for t in _ranked(universe) if t.cik not in loaded][:documents]:
            if fetch(url, t, source="backfill") == "done":
                out["documents"] += 1
    return out


# -------------------------------------------------------------- poll, sweep


def feed_forms() -> tuple[str, ...]:
    """The forms the feed is read for: `WATCH_FORMS`, and every other indexed
    form that alerts (`ALERT_FORMS`: by default 20-F, 40-F and 6-K, which the
    foreign companies people research file). One request each per poll."""
    extra = sorted(f for f in alerts.forms()
                   if f in INDEX_FORMS and f not in WATCH_FORMS and "/" not in f)
    return WATCH_FORMS + tuple(extra)


def read_feed(since: datetime | None) -> list[edgar.LatestFiling]:
    """The feed's filings of the watched forms back to `since` (a page per
    form when there is no `since`), newest first."""
    out: list[edgar.LatestFiling] = []
    for form in feed_forms():
        for page in range(MAX_PAGES):
            entries = edgar.latest_filings(form, start=page * 100)
            out.extend(entries)
            oldest = min((e.accepted_at for e in entries if e.accepted_at), default=None)
            if (len(entries) < 100 or since is None or oldest is None
                    or oldest <= since - OVERLAP):
                break
    return out


def _last_good(url: str | None) -> datetime | None:
    with session_scope(url) as db:
        return db.execute(select(func.max(SyncRun.started_at)).where(
            SyncRun.error.is_(None), SyncRun.finished_at.is_not(None))).scalar()


def _indexed(url: str | None, accessions: set[str]) -> set[str]:
    if not accessions:
        return set()
    with session_scope(url) as db:
        return set(db.execute(select(Filing.accession).where(
            Filing.accession.in_(accessions))).scalars())


@dataclass
class Found:
    """What one check of EDGAR turned up: how many filings it listed, and the
    tracked companies with something new."""
    seen: int = 0
    companies: list[Tracked] = field(default_factory=list)
    #: per CIK, the accessions the feed listed
    listed: dict[str, set[str]] = field(default_factory=dict)


def _record(url: str | None, kind: str, work, *, alert_since: datetime,
            universe: list[Tracked] | None = None, deliver=None,
            queue: bool = False) -> SyncRun:
    """Run `work()` → Found as a `sync_runs` row, and refresh each company it
    found: `new` counts filings indexed, `fetched` filings downloaded,
    `failed` companies EDGAR could not serve.

    Every company's filing list is read and its alerts announced first; then
    `deliver()` emails them; only then come the statements and downloads,
    which can take minutes."""
    with session_scope(url) as db:
        run = SyncRun(kind=kind, started_at=_now())
        db.add(run)
        db.flush()
        run_id = run.id
    new = fetched = failed = 0
    error = None
    found = Found()
    try:
        found = work()
        indexed: list[Indexed] = []
        for t in found.companies:
            try:
                ix = index(url, t, alert_since=alert_since, just_filed=found.listed.get(t.cik))
                announce(url, ix)
            except Exception as exc:
                log.warning("%s: %s: %s", kind, t.ticker, str(exc)[:200])
                failed += 1
                continue
            indexed.append(ix)
            new += len(ix.out.new)
            for acc in ix.out.new:
                log.info("%s: %s indexed %s", kind, ix.out.ticker, acc)
        if deliver is not None and any(ix.alertable for ix in indexed):
            try:
                deliver()
            except Exception:                     # alerting never stops a sync
                log.exception("%s: delivering alerts failed", kind)
        for ix in indexed:
            try:
                fetched += len(complete(url, ix, queue=queue).fetched)
            except Exception as exc:
                log.warning("%s: %s: %s", kind, ix.out.ticker, str(exc)[:200])
                failed += 1
        tracked = {t.cik: t for t in (universe if universe is not None else load())}
        fetched += len(retry_downloads(url, tracked, queue=queue))
    except Exception as exc:
        log.exception("%s failed", kind)
        error = f"{type(exc).__name__}: {exc}"[:500]
    with session_scope(url) as db:
        run = db.get(SyncRun, run_id)
        run.finished_at, run.seen, run.new = _now(), found.seen, new
        run.fetched, run.failed, run.error = fetched, failed, error
        return run


def poll(url: str | None, universe: list[Tracked], *, deliver=None,
         queue: bool = False) -> SyncRun:
    """One look at EDGAR's latest-filings feed; brings each watched company
    with a filing not indexed yet up to date, and with `deliver` emails its
    alerts before the slower work."""
    tracked = {t.cik: t for t in universe}
    last = _last_good(url)

    def work() -> Found:
        entries = [e for e in read_feed(last) if e.cik in tracked]
        known = _indexed(url, {e.accession for e in entries})
        fresh = [e for e in entries if e.accession not in known]
        listed: dict[str, set[str]] = {}
        for e in fresh:
            listed.setdefault(e.cik, set()).add(e.accession)
        return Found(seen=len(entries), companies=[tracked[c] for c in listed],
                     listed=listed)

    # alert on what was filed since the last look; on a first poll, the last
    # half hour rather than a page of the last day
    since = (last - OVERLAP) if last else _now() - timedelta(minutes=30)
    run = _record(url, "poll", work, alert_since=max(since, _now() - ALERT_WINDOW),
                  universe=universe, deliver=deliver, queue=queue)
    log.info("poll: %d filings from watched companies listed, %d new, %d downloaded, "
             "%d companies failed%s", run.seen, run.new, run.fetched, run.failed,
             f" — {run.error}" if run.error else "")
    return run


def sweep(url: str | None, universe: list[Tracked], since: datetime, *,
          deliver=None, queue: bool = False) -> SyncRun:
    """Every watched company's filing list, read again: the catch-up when the
    worker was away longer than the feed reaches back. Filings accepted since
    `since` alert."""
    run = _record(url, "sweep", lambda: Found(seen=0, companies=list(universe)),
                  alert_since=max(since, _now() - ALERT_WINDOW), universe=universe,
                  deliver=deliver, queue=queue)
    log.info("sweep since %s: %d new filings, %d downloaded, %d companies failed",
             since.isoformat(), run.new, run.fetched, run.failed)
    return run


# --------------------------------------------------------------- embedding


def embed_pass(url: str | None, *, max_chunks: int = EMBED_PASS) -> int:
    """Embeds up to `max_chunks` chunks, newest filing first. Raises
    `EmbeddingError` when the provider refuses (rate limit, quota, keys) or
    every chunk it tried failed; what was embedded before that is kept."""
    from parallx_retrieval.embed import EmbeddingError
    from workers import embedding_worker
    r = embedding_worker.run(url=url, max_chunks=max_chunks)
    if r.remaining and not r.embedded and r.failed:
        raise EmbeddingError(f"{r.failed} chunks failed and none embedded: {r.errors[-1]}")
    return r.embedded


def pending_chunks(url: str | None) -> int:
    """Chunks the configured model has yet to embed (none, with no model
    configured: there is nothing to embed them with)."""
    from parallx_db.repositories import embedding_plan
    from parallx_retrieval.embed import EmbeddingError, default_provider
    try:
        e = default_provider()
    except EmbeddingError:
        return 0
    with session_scope(url) as db:
        return len(embedding_plan(db, provider=e.name, model=e.model)[1])


# ------------------------------------------------------------------- watch


class Watch:
    """The loop. Split out from `watch` so a test can turn it by hand.

    `every` fixes the time between polls; without it, `poll_every` decides.
    `transport` is how email goes: "env" reads MAIL_TRANSPORT once, here."""

    def __init__(self, url: str | None, *, every: timedelta | None = None,
                 clock=_now, sleep=time.sleep, transport="env") -> None:
        self.url, self.every, self.clock, self.sleep = url, every, clock, sleep
        self.next_poll = clock()
        self.next_deliver = clock()
        self.embed_after = clock()
        self.embed_wait = EMBED_BACKOFF[0]
        self.index_failed: dict[str, datetime] = {}
        self.stopping = False
        self.transport = alerts.mail_transport() if transport == "env" else transport

    def interval(self) -> timedelta:
        return self.every or poll_every(self.clock())

    def deliver(self) -> bool:
        """New filings handed out, emails composed and sent; True when there
        was anything to do."""
        self.next_deliver = self.clock() + DELIVER_EVERY
        return bool(alerts.deliver(self.url, transport=self.transport, now=self.clock()))

    def catch_up(self, universe: list[Tracked]) -> None:
        last = _last_good(self.url)
        if last is not None and self.clock() - last > CATCHUP_AFTER:
            log.info("last good check of EDGAR was %s; sweeping for what was filed since",
                     last.isoformat())
            sweep(self.url, universe, since=last - OVERLAP, deliver=self.deliver, queue=True)

    def turn(self) -> str:
        """One step of the loop; says which."""
        # tools/sp500.py may have refreshed the list, and people research more
        universe = watched(self.url)
        if self.clock() >= self.next_poll:
            poll(self.url, universe, deliver=self.deliver, queue=True)
            self.next_poll = self.clock() + self.interval()
            return "poll"
        if self.clock() >= self.next_deliver and self.deliver():
            return "deliver"
        if run_queued_download(self.url) is not None:
            return "download"
        if self.clock() >= self.embed_after and pending_chunks(self.url):
            from parallx_retrieval.embed import EmbeddingError
            try:
                n = embed_pass(self.url)
            except EmbeddingError as exc:
                self.embed_after = self.clock() + self.embed_wait
                log.warning("embedding paused for %s: %s", self.embed_wait, str(exc)[:300])
                self.embed_wait = min(self.embed_wait * 2, EMBED_BACKOFF[1])
                return "embed-paused"
            self.embed_wait = EMBED_BACKOFF[0]
            log.info("embedded %d chunks; %d to go", n, pending_chunks(self.url))
            return "embed"
        queue = backfill_queue(self.url, universe, failed=self.index_failed)
        if queue:
            t = queue[0]
            try:
                r = refresh(self.url, t)
                log.info("indexed %s: %d filings, %d facts; %d companies to go",
                         r.ticker, len(r.new), r.facts, len(queue) - 1)
            except Exception as exc:
                self.index_failed[t.cik] = self.clock()
                log.warning("indexing %s failed: %s", t.ticker, str(exc)[:200])
            return "backfill"
        return "idle"

    def run(self) -> None:
        self.catch_up(watched(self.url))
        while not self.stopping:
            try:
                step = self.turn()
            except Exception:              # a bad turn must not end the watch
                log.exception("sync turn failed")
                step = "error"
            if step in ("idle", "error"):
                # nothing to do until the next poll or delivery, or the
                # embedding pause ends
                wake = min(self.next_poll, self.next_deliver)
                if self.embed_after > self.clock():
                    wake = min(wake, self.embed_after)
                self.sleep(max(1.0, min(60.0, (wake - self.clock()).total_seconds())))


def watch(url: str | None = None, *, every: timedelta | None = None) -> None:
    w = Watch(url, every=every)

    def stop(*_):
        log.info("stopping after this step")
        w.stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("watching %d companies; polling EDGAR %s; %s", len(watched(url)),
             f"every {every.total_seconds() / 60:g} minutes" if every else
             "every minute in its filing hours (6 a.m.-10 p.m. ET, weekdays), "
             f"every {POLL_EVERY.total_seconds() / 60:g} minutes otherwise",
             alerts.describe(w.transport))
    w.run()


# ------------------------------------------------------------------ status


def status(url: str | None = None) -> dict:
    from parallx_db.sync import status as db_status
    with session_scope(url) as db:
        return db_status(db, [t.cik for t in load()])


def main() -> int:
    ap = argparse.ArgumentParser(prog="parallx-sync", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("watch", help="run forever: poll, email alerts, download, embed, "
                                     "backfill")
    w.add_argument("--every", type=int, default=None, metavar="MINUTES",
                   help="minutes between polls (default: 1 in EDGAR's filing hours, "
                        "6 a.m.-10 p.m. ET on weekdays; 10 otherwise)")
    b = sub.add_parser("backfill", help="filing lists and statements for companies missing them")
    b.add_argument("--limit", type=int)
    b.add_argument("--documents", type=int, default=0, metavar="N",
                   help="also download the latest annual report of the first N companies")
    sub.add_parser("poll", help="one look at EDGAR's latest filings, and its alerts")
    s = sub.add_parser("sweep", help="every company's filing list, since a time")
    s.add_argument("--since", required=True, type=datetime.fromisoformat)
    sub.add_parser("deliver", help="alerts due now: new filings handed out, digests whose "
                                   "time has come, emails composed and sent")
    sub.add_parser("status", help="coverage, freshness, and what's pending")
    args = ap.parse_args()

    if args.cmd not in ("status", "deliver") and not edgar.has_user_agent():
        ap.error("set SEC_USER_AGENT (e.g. 'Parallx ingest (you@example.com)'); "
                 "SEC refuses anonymous automated traffic")
    if args.cmd == "watch":
        watch(every=timedelta(minutes=args.every) if args.every else None)
    elif args.cmd == "deliver":
        print(json.dumps(alerts.deliver(None).as_dict()))
    elif args.cmd == "backfill":
        print(json.dumps(backfill(None, load(), limit=args.limit, documents=args.documents)))
    elif args.cmd in ("poll", "sweep"):
        transport = alerts.mail_transport()

        def deliver():
            alerts.deliver(None, transport=transport)
        if args.cmd == "poll":
            r = poll(None, watched(None), deliver=deliver)
        else:
            since = args.since if args.since.tzinfo else args.since.replace(tzinfo=timezone.utc)
            r = sweep(None, watched(None), since, deliver=deliver)
        print(json.dumps({"seen": r.seen, "new": r.new, "fetched": r.fetched,
                          "failed": r.failed, "error": r.error}))
    else:
        print(json.dumps(status(), indent=2, default=str))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())
