"""Filing alerts: your settings, the new filings, a filing's page, unsubscribing.

    GET  /v1/me/alerts             your alert settings, and how alerts reach you
    POST /v1/me/alerts             change them: on or off, the digest's time and zone
    GET  /v1/me/filings            new filings by the companies you research
    GET  /v1/filings/{accession}   one filing as its alert states it, and what changed
    POST /v1/alerts/unsubscribe    ?token=… — one click, from an email (RFC 8058)
    GET  /v1/alerts/unsubscribe    ?token=… — a person following the link: to the app's page
    POST /v1/alerts/resubscribe    ?token=… — undo it

Who hears of a filing as it is filed is the plan's to say
(`plans.entitlements.filing_alerts`), read here and in the sync worker, never
in the page: on the digest, `GET /v1/me/filings` lists filings only up to the
last digest time, and counts the rest. See `parallx_db.alerts`.
"""
from __future__ import annotations

import os
from datetime import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi import Path as PathParam
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from parallx_db import Company, Filing, User
from parallx_db import alerts as store

from ..access import require_access
from ..deps import get_db
from ..errors import ApiError
from ..schemas import AlertFilingOut, AlertSettingsIn, AlertSettingsOut, MyFilingsOut, UnsubscribeOut
from ..viewer import Viewer, get_viewer

router = APIRouter(tags=["alerts"])

TOKEN = Query(..., min_length=20, max_length=64, description="the token in the email's link")


def app_url() -> str:
    return os.environ.get("APP_URL", "http://localhost:3000").rstrip("/")


def _mode(s, viewer: Viewer) -> str:
    """As the sync worker decides it (`alerts.mode_of`): what the app lists is
    what the email does, whoever is calling and how."""
    return store.mode_of(s, viewer.user_id)


def _settings(s, viewer: Viewer) -> AlertSettingsOut:
    p = store.preferences(s, viewer.user_id)
    user = s.get(User, viewer.user_id)
    mode = _mode(s, viewer)
    problem = None
    if not user.email:
        problem = "no_email"
    elif not user.email_verified:
        problem = "email_unverified"
    return AlertSettingsOut(
        enabled=p.enabled, mode=mode, digest_time=p.digest_time.strftime("%H:%M"),
        timezone=p.timezone,
        next_digest_at=p.next_digest_at if mode == "digest" and p.enabled else None,
        last_digest_at=p.last_digest_at, email=user.email, email_problem=problem,
        sent=store.delivery_counts(s, viewer.user_id))


@router.get("/me/alerts", response_model=AlertSettingsOut, summary="Your alert settings")
async def my_alerts(viewer: Viewer = Depends(get_viewer),
                    db: AsyncSession = Depends(get_db)) -> AlertSettingsOut:
    out = await db.run_sync(lambda s: _settings(s, viewer))
    await db.commit()                         # a first look keeps the defaults it made
    return out


@router.post("/me/alerts", response_model=AlertSettingsOut, summary="Change your alert settings")
async def set_alerts(body: AlertSettingsIn, viewer: Viewer = Depends(get_viewer),
                     db: AsyncSession = Depends(get_db)) -> AlertSettingsOut:
    if body.timezone is not None and not store.valid_timezone(body.timezone):
        raise ApiError(422, "unknown_timezone",
                       f"{body.timezone} is not a time zone. Use a name like America/New_York.")
    at = time.fromisoformat(body.digest_time) if body.digest_time else None

    def write(s) -> AlertSettingsOut:
        store.update_preferences(s, viewer.user_id, enabled=body.enabled, digest_time=at,
                                 tz=body.timezone)
        return _settings(s, viewer)
    out = await db.run_sync(write)
    await db.commit()
    return out


@router.get("/me/filings", response_model=MyFilingsOut,
            summary="New filings by the companies you research")
async def my_filings(limit: int = Query(20, ge=1, le=50), viewer: Viewer = Depends(get_viewer),
                     db: AsyncSession = Depends(get_db)) -> MyFilingsOut:
    out = await db.run_sync(lambda s: store.feed(s, viewer.user_id, app_url=app_url(),
                                                 mode=_mode(s, viewer), limit=limit))
    await db.commit()
    return MyFilingsOut(**out)


@router.get("/filings/{accession}", response_model=AlertFilingOut,
            summary="A filing, as its alert states it, and what changed")
async def filing(accession: str = PathParam(..., pattern=r"^\d{10}-\d{2}-\d{6}$"),
                 viewer: Viewer = Depends(get_viewer),
                 db: AsyncSession = Depends(get_db)) -> AlertFilingOut:
    row = (await db.execute(select(Filing.id, Company.id, Company.ticker, Company.name)
                            .join(Company, Company.id == Filing.company_id)
                            .where(Filing.accession == accession))).first()
    if row is None:
        raise ApiError(404, "unknown_filing", "Parallx has no filing with that accession number.")
    filing_id, company_id, ticker, name = row
    await require_access(db, viewer, company_id, ticker or name)

    def read(s) -> dict:
        f = s.get(Filing, filing_id)
        return store.filing_item(s, f, s.get(Company, company_id), app_url=app_url(), limit=None)
    return AlertFilingOut(**await db.run_sync(read))


@router.post("/alerts/unsubscribe", response_model=UnsubscribeOut,
             summary="Turn email alerts off, from an email's link")
async def unsubscribe(token: str = TOKEN, db: AsyncSession = Depends(get_db)) -> UnsubscribeOut:
    """One click: the mail client's List-Unsubscribe-Post (RFC 8058), or the
    app's /unsubscribe page. The token turns email alerts off for its owner and
    can do nothing else, so no sign-in is asked for."""
    return await _set_by_token(db, token, False)


@router.get("/alerts/unsubscribe", include_in_schema=False)
async def unsubscribe_page(token: str = TOKEN) -> RedirectResponse:
    """A GET changes nothing — link scanners follow links — it opens the app's
    page, which unsubscribes in one click and offers to undo it."""
    return RedirectResponse(f"{app_url()}/unsubscribe?{urlencode({'token': token})}",
                            status_code=303)


@router.post("/alerts/resubscribe", response_model=UnsubscribeOut,
             summary="Turn email alerts back on, from an email's link")
async def resubscribe(token: str = TOKEN, db: AsyncSession = Depends(get_db)) -> UnsubscribeOut:
    return await _set_by_token(db, token, True)


async def _set_by_token(db: AsyncSession, token: str, enabled: bool) -> UnsubscribeOut:
    p = await db.run_sync(lambda s: store.set_enabled_by_token(s, token, enabled))
    if p is None:
        raise ApiError(404, "unknown_token",
                       "This link doesn't match any account. Turn alerts on or off in your "
                       "account settings instead.")
    await db.commit()
    return UnsubscribeOut(enabled=enabled)

