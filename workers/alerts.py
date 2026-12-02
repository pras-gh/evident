"""Alerts for new filings: what the sync worker says when a watched company files.

Two kinds, both from the same new filing:

* **The log line and the webhook** (`send`). Every alert is logged. With
  `ALERT_WEBHOOK_URL` set, each is also POSTed there as JSON: `text` (one
  line, which Slack's incoming webhooks display) and `filing` (the fields,
  for a receiver of your own). Best effort: a webhook that is down never stops
  a sync, and a filing whose alert was not delivered keeps `alerted_at` null.
* **Email to the people who have the company** (`deliver`): as filed on Iix
  and IIx, in a daily digest on Free, each person a filing once — the rules
  are `parallx_db.alerts`; the transports are `workers/mail.py`. Every email
  says what was filed, when EDGAR accepted it and which trading session that
  was, what changed where Parallx can cite the paragraph, and links to the
  filing in the app; every one carries a one-click unsubscribe.

`ALERT_FORMS` (default "10-K,10-Q,8-K,20-F,40-F,6-K") limits which forms
alert. Links in email go to `APP_URL`.

Alerts state what was filed and what changed. They are not investment advice,
and say so.
"""
from __future__ import annotations

import dataclasses
import html
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from parallx_db.alerts import alert_forms
from parallx_parser import edgar
from parallx_parser import forms as forms_

log = logging.getLogger("parallx.alerts")


@dataclass(frozen=True, slots=True)
class NewFiling:
    ticker: str
    company: str
    cik: str
    accession: str
    form_type: str
    accepted_at: datetime
    report_date: date | None = None
    items: str | None = None
    primary_document: str | None = None


def forms() -> set[str]:
    return set(alert_forms())


def about(f: NewFiling) -> str:
    """What a filing is, in words: ": results of operations", or " for the
    period ended 2026-10-26"."""
    said = forms_.about(f.form_type, f.items, f.report_date)
    if not said:
        return ""
    return f": {said}" if f.form_type.startswith(("8-K", "6-K")) else f" {said}"


def _article(form_type: str) -> str:
    return "an" if form_type[0] in "8AEFHILMNORSX" else "a"


def text(f: NewFiling) -> str:
    name = forms_.FORM_NAMES.get(f.form_type, "filing")
    return f"{f.ticker} filed {_article(f.form_type)} {f.form_type} ({name}){about(f)}"


def link(f: NewFiling) -> str:
    return edgar.public_url(f.cik, f.accession)


def send(filings: list[NewFiling], *, post=None) -> list[str]:
    """Alerts for `filings` of the alerting forms; returns the accessions
    whose alert went out (logged, and delivered if a webhook is set)."""
    url = os.environ.get("ALERT_WEBHOOK_URL")
    wanted = forms()
    sent: list[str] = []
    for f in filings:
        if f.form_type not in wanted:
            continue
        line = text(f)
        log.info("alert: %s — %s", line, link(f))
        if url:
            try:
                (post or _post)(url, {
                    "text": f"{line} <{link(f)}|on EDGAR>",
                    "filing": {"ticker": f.ticker, "company": f.company, "cik": f.cik,
                               "accession": f.accession, "form_type": f.form_type,
                               "accepted_at": f.accepted_at.isoformat(),
                               "items": f.items, "url": link(f)},
                })
            except Exception as exc:          # alerting never stops a sync
                log.warning("alert for %s not delivered: %s", f.accession, str(exc)[:200])
                continue
        sent.append(f.accession)
    return sent


def _post(url: str, body: dict) -> None:
    import httpx
    httpx.post(url, json=body, timeout=10).raise_for_status()


# -------------------------------------------------------------------- email


NOT_ADVICE = ("Parallx alerts say what was filed and what changed, with the paragraph "
              "that shows each change. They are not investment advice.")


def said(item: dict) -> str:
    """A filing in words, from `parallx_db.alerts.filing_item`: "NVDA filed an
    8-K (current report): results of operations"."""
    form, about_ = item["form_type"], item.get("about")
    tail = ""
    if about_:
        tail = f": {about_}" if form.startswith(("8-K", "6-K")) else f" {about_}"
    return f"{item['ticker']} filed {_article(form)} {form} ({item['form_name']}){tail}"


def _session_line(item: dict) -> str:
    from parallx_parser.market import ET
    s = item["session"]
    line = s["label"]
    if s.get("trade_date"):
        accepted = datetime.fromisoformat(item["accepted_at"]).astimezone(ET).date()
        trade = date.fromisoformat(s["trade_date"])
        if trade != accepted:
            line += f"; trades carry {trade:%a} {trade.day} {trade:%b}'s date"
    return line


def _changes_text(item: dict) -> list[str]:
    ch = item.get("changes") or {}
    out = ["What changed"]
    for c in ch.get("items") or []:
        out.append(f"- {c['title']}. {c['summary']}")
        page = f" (p. {c['page']})" if c.get("page") else ""
        out.append(f"  “{c['quote']}”{page}")
        out.append(f"  The paragraph: {c['evidence_url']}")
    if ch.get("more"):
        out.append(f"- {ch['more']} more on the filing's page.")
    if ch.get("note"):
        out.append(ch["note"])
    return out


def _item_text(item: dict, *, heading: bool = True) -> list[str]:
    lines = [said(item), item["company"], ""] if heading else []
    lines += [f"Accepted by EDGAR: {item['accepted_label']}",
              f"Trading session: {_session_line(item)}"]
    if item.get("items"):
        lines.append(f"Items: {', '.join(item['items'])}")
    lines += ["", *_changes_text(item), "",
              f"Open in Parallx: {item['url']}", f"On EDGAR: {item['edgar_url']}"]
    return lines


def _footer_text(links: dict, why: str) -> list[str]:
    return ["", "--", why, NOT_ADVICE,
            f"Alert settings: {links['settings']}",
            f"Unsubscribe from these emails: {links['unsubscribe']}"]


_H = html.escape
_STYLE = {
    "body": "margin:0;padding:24px 16px;background:#f6f6f4;color:#1c1c1a;"
            "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;"
            "font-size:15px;line-height:1.5",
    "card": "max-width:600px;margin:0 auto 16px;background:#ffffff;border:1px solid #e4e4df;"
            "border-radius:8px;padding:20px",
    "h": "margin:0 0 4px;font-size:17px;font-weight:600",
    "muted": "color:#5f5f5a;font-size:13px",
    "quote": "margin:6px 0 0;padding:6px 10px;border-left:3px solid #c9c9c2;color:#33332f",
    "a": "color:#1f4fd1",
    "foot": "max-width:600px;margin:0 auto;color:#5f5f5a;font-size:12px",
}


def _a(href: str, label: str) -> str:
    return f'<a href="{_H(href)}" style="{_STYLE["a"]}">{_H(label)}</a>'


def _item_html(item: dict) -> str:
    ch = item.get("changes") or {}
    rows = [f'<p style="{_STYLE["h"]}">{_H(said(item))}</p>',
            f'<p style="margin:0 0 12px;{_STYLE["muted"]}">{_H(item["company"])}</p>',
            f'<p style="margin:0">Accepted by EDGAR: {_H(item["accepted_label"])}<br>'
            f'Trading session: {_H(_session_line(item))}'
            + (f'<br>Items: {_H(", ".join(item["items"]))}' if item.get("items") else "")
            + "</p>",
            '<p style="margin:14px 0 4px;font-weight:600">What changed</p>']
    for c in ch.get("items") or []:
        page = f" (p. {c['page']})" if c.get("page") else ""
        rows.append(f'<div style="margin:0 0 10px"><div>{_H(c["title"])}. '
                    f'<span style="{_STYLE["muted"]}">{_H(c["summary"])}</span></div>'
                    f'<blockquote style="{_STYLE["quote"]}">“{_H(c["quote"])}”'
                    f'{_H(page)}</blockquote>'
                    f'<div style="{_STYLE["muted"]}">{_a(c["evidence_url"], "See the paragraph")}'
                    f'</div></div>')
    if ch.get("more"):
        rows.append(f'<p style="margin:0">{ch["more"]} more on the filing’s page.</p>')
    if ch.get("note"):
        rows.append(f'<p style="margin:0;{_STYLE["muted"]}">{_H(ch["note"])}</p>')
    rows.append(f'<p style="margin:14px 0 0">{_a(item["url"], "Open in Parallx")} &nbsp;·&nbsp; '
                f'{_a(item["edgar_url"], "On EDGAR")}</p>')
    return f'<div style="{_STYLE["card"]}">{"".join(rows)}</div>'


def _page(intro: str, cards: list[str], links: dict, why: str) -> str:
    foot = (f'<div style="{_STYLE["foot"]}"><p>{_H(why)} {_H(NOT_ADVICE)}</p>'
            f'<p>{_a(links["settings"], "Alert settings")} &nbsp;·&nbsp; '
            f'{_a(links["unsubscribe"], "Unsubscribe from these emails")}</p></div>')
    head = (f'<p style="max-width:600px;margin:0 auto 12px">{_H(intro)}</p>' if intro else "")
    return (f'<!doctype html><html><body style="{_STYLE["body"]}">{head}{"".join(cards)}'
            f'{foot}</body></html>')


def render(kind: str, payload: dict, *, to: str, key: str):
    """The email for an `alert_emails` row: subject, text, HTML and the
    unsubscribe headers (RFC 8058 one-click). Deterministic: a retry renders
    the same message, so the provider's idempotency key matches it."""
    from workers.mail import Message
    links = payload["links"]
    items = payload["filings"]
    tickers = list(dict.fromkeys(i["ticker"] for i in items))
    if kind == "instant":
        [item] = items
        subject = said(item)
        why = f"You get this because you research {item['ticker']} on Parallx."
        text_ = "\n".join(_item_text(item) + _footer_text(links, why))
        html_ = _page("", [_item_html(item)], links, why)
    else:
        n = len(items) + payload.get("more", 0)
        names = ", ".join(tickers[:3]) + (" and more" if len(tickers) > 3 else "")
        subject = f"Your Parallx digest: {n} new filing{'s' if n != 1 else ''} ({names})"
        intro = (f"What the companies you research filed since your last digest — "
                 f"{n} filing{'s' if n != 1 else ''}.")
        why = ("You get this daily digest because you research these companies on Parallx. "
               f"It comes at {payload['digest']['time']} {payload['digest']['timezone']}.")
        body = [intro, ""]
        for item in items:
            body += ["=" * 8, *_item_text(item), ""]
        more = payload.get("more", 0)
        if more:
            body.append(f"And {more} more: {links['app']}")
        text_ = "\n".join(body + _footer_text(links, why))
        cards = [_item_html(i) for i in items]
        if more:
            cards.append(f'<div style="{_STYLE["card"]}">And {more} more: '
                         f'{_a(links["app"], "see them in Parallx")}</div>')
        html_ = _page(intro, cards, links, why)
    headers = {"List-Unsubscribe": f"<{links['unsubscribe_post']}>",
               "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return Message(to=to, subject=subject, text=text_, html=html_, key=key, headers=headers)


# ----------------------------------------------------------------- delivery


def mail_transport():
    """The transport MAIL_TRANSPORT configures, or None when email is off. A
    configuration that doesn't add up turns email off with an error in the
    log; it never stops the sync."""
    from workers import mail
    try:
        transport = mail.from_env()
    except mail.MailConfigError as exc:
        log.error("email alerts are off: %s", exc)
        return None
    if transport is not None and os.environ.get("APP_ENV") == "production" and \
            not os.environ.get("APP_URL", "").startswith("https://"):
        log.error("email alerts are off: APP_URL must be the app's https:// address, "
                  "which every alert links to")
        return None
    return transport


def describe(transport) -> str:
    if transport is None:
        return "email alerts off (set MAIL_TRANSPORT and MAIL_FROM)"
    if transport.name == "log":
        return "email alerts written to the log (MAIL_TRANSPORT=log), not sent"
    return f"email alerts sent by {transport.name}"


@dataclass
class Delivered:
    #: news filings handed out, and the deliveries that queued
    filings: int = 0
    queued: int = 0
    #: emails composed, and what became of the attempts to send
    composed: int = 0
    sent: int = 0
    retrying: int = 0
    failed: int = 0
    unconfirmed: int = 0
    #: the transport, or "off"
    email: str = "off"

    def __bool__(self) -> bool:
        return bool(self.filings or self.composed or self.sent or self.retrying
                    or self.failed or self.unconfirmed)

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def deliver(url: str | None, *, transport="env", app_url: str | None = None,
            now: datetime | None = None, budget: timedelta = timedelta(seconds=45),
            limit: int = 500) -> Delivered:
    """One round of email alerts: news handed out to the people who have each
    company, instant alerts and due digests composed, and every email due
    sent — for at most `budget`, so a poll is not held up; what is left goes
    next round. With email off, deliveries wait in the queue and the app lists
    the filings all the same."""
    from parallx_db import alerts as store
    from parallx_db import session_scope

    t = mail_transport() if transport == "env" else transport
    app = (app_url or os.environ.get("APP_URL") or "http://localhost:3000").rstrip("/")
    out = Delivered(email=t.name if t is not None else "off")
    with session_scope(url) as db:
        fo = store.fan_out(db, forms=forms(), now=now)
    out.filings, out.queued = fo.filings, fo.instant + fo.digest
    if t is None:
        return out
    with session_scope(url) as db:
        out.composed += len(store.compose_instant(db, app_url=app, now=now))
    with session_scope(url) as db:
        out.composed += len(store.compose_digests(db, app_url=app, now=now))
    with session_scope(url) as db:
        store.recover_stale(db, transport=t.name, idempotent=t.idempotent, now=now)

    stop = time.monotonic() + budget.total_seconds()
    for _ in range(limit):
        if time.monotonic() > stop:
            break
        with session_scope(url) as db:
            # committed as `sending` when this block ends, before the send
            e = store.claim_email(db, transport=t.name, idempotent=t.idempotent, now=now)
            if e is None:
                break
            email_id, key = e.id, e.key
            try:
                msg = render(e.kind, e.payload, to=e.to_address, key=e.key)
            except Exception as exc:
                log.exception("email %s could not be rendered", key)
                e.status, e.error = "failed", f"could not be rendered: {exc}"[:500]
                out.failed += 1
                continue
        try:
            outcome = t.send(msg)
        except Exception as exc:                   # a transport bug: it may have sent
            log.exception("email %s: the %s transport failed", key, t.name)
            outcome = store.Outcome("unknown", error=f"{type(exc).__name__}: {exc}"[:500])
        with session_scope(url) as db:
            status = store.record_outcome(db, email_id, outcome, transport=t.name,
                                          idempotent=t.idempotent, now=now)
        if status == "sent":
            out.sent += 1
            log.info("email %s sent by %s", key, t.name)
            continue
        if status == "queued":
            out.retrying += 1
        elif status == "failed":
            out.failed += 1
        else:
            out.unconfirmed += 1
        log.warning("email %s %s: %s", key, status, (outcome.error or "")[:300])
    if out:
        log.info("alerts: %d new filings handed out, %d deliveries queued, %d emails "
                 "composed, %d sent, %d to retry, %d failed, %d unconfirmed (%s)",
                 out.filings, out.queued, out.composed, out.sent, out.retrying,
                 out.failed, out.unconfirmed, out.email)
    return out
