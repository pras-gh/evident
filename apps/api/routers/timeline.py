"""Company timeline: what changed between filings, and where it says so.

    GET /v1/company/{ticker}/timeline

Computed on read from `documents` and `entity_mentions` by
`parallx_graph.timeline` — no stored copy to drift, and a re-extracted filing
changes the timeline the moment it lands. Not to be confused with
`/v1/companies/{ticker}/timeline`, the raw `timeline_events` log.

Every change carries the paragraph that shows it, with the chunk id and
paragraph id the evidence viewer resolves.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from parallx_db import Company
from parallx_db import timeline as shared
from parallx_graph import timeline as engine

from ..deps import get_db
from ..access import get_company
from ..schemas import (CompanyTimelineOut, TimelineEntryOut, TimelineEvidenceOut,
                       TimelineFilingOut, TimelineFilingRef, TimelineKind,
                       TimelineThresholds, TimelineTopicOut)

router = APIRouter(prefix="/company", tags=["timeline"])

#: Always sec.gov, whatever origin a filing was ingested from — a link built
#: from the stored source URL would point at a fixture server in the demo.
EDGAR_ARCHIVES = "https://www.sec.gov/Archives/edgar/data"


def filing_url(cik: str, accession: str) -> str:
    return f"{EDGAR_ARCHIVES}/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"


async def load_timeline(db: AsyncSession, company: Company) -> engine.Timeline:
    """`parallx_db.timeline.load_timeline`, which the alert worker reads too."""
    company_id = company.id
    return await db.run_sync(lambda sync: shared.load_timeline(sync, company_id))


def _ref(f: engine.Filing | None) -> TimelineFilingRef | None:
    if f is None:
        return None
    return TimelineFilingRef(document_id=f.document_id, accession=f.accession,
                             form_type=f.form_type, fiscal_period=f.fiscal_period,
                             filed_at=f.filed_at)


def entry(e: engine.Event, forms: dict[int, str]) -> TimelineEntryOut:
    ev = e.evidence
    return TimelineEntryOut(
        id=e.key, date=e.date, date_label=f"{e.date:%b %Y}", kind=e.kind,
        category=e.category, title=e.title, summary=e.summary,
        topic=(TimelineTopicOut(slug=e.topic.slug, name=e.topic.name,
                                entity_type=e.topic.entity_type) if e.topic else None),
        filing=_ref(e.filing), compared_with=_ref(e.compared_with),
        paragraphs=e.paragraphs, previous_paragraphs=e.previous_paragraphs,
        evidence=None if ev is None else TimelineEvidenceOut(
            chunk_id=ev.chunk_id, paragraph_id=ev.paragraph_id,
            document_id=ev.document_id, page=ev.page, quote=ev.quote,
            confidence=ev.confidence, new_paragraph=ev.new_paragraph,
            citation=(f"{forms.get(ev.document_id, '?')} · "
                      f"{f'p. {ev.page}' if ev.page else 'page unknown'}")),
    )


@router.get("/{ticker}/timeline", response_model=CompanyTimelineOut,
            summary="What changed between filings")
async def company_timeline(
    company: Company = Depends(get_company),
    db: AsyncSession = Depends(get_db),
    category: str | None = Query(None, description="Risk, Product, Geography, …, "
                                                   "or Filing; case-insensitive"),
    kind: TimelineKind | None = Query(None),
    entity: str | None = Query(None, description="one entity, by slug"),
    since: date | None = Query(None, description="events on or after this date"),
    limit: int = Query(100, ge=1, le=500),
) -> CompanyTimelineOut:
    timeline = await load_timeline(db, company)

    # Filters apply after the build: `since` must not change what a filing was
    # compared with, or the first filing after it would become a baseline.
    def wanted(e: engine.Event) -> bool:
        return ((kind is None or e.kind == kind)
                and (entity is None or (e.topic and e.topic.slug == entity))
                and (since is None or e.date >= since))

    events = [e for e in timeline.events if wanted(e)]
    categories: dict[str, int] = {}
    for e in events:
        categories[e.category] = categories.get(e.category, 0) + 1
    withheld = [e for e in timeline.withheld if wanted(e)]
    if category:
        events = [e for e in events if e.category.lower() == category.lower()]
        withheld = [e for e in withheld if e.category.lower() == category.lower()]

    forms = {f.document_id: f.form_type for f in timeline.filings}
    return CompanyTimelineOut(
        ticker=company.ticker, company=company.name,
        filings=[TimelineFilingOut(
            document_id=f.document_id, accession=f.accession, form_type=f.form_type,
            fiscal_period=f.fiscal_period, filed_at=f.filed_at, page_count=f.page_count,
            coverage=timeline.coverage.get(f.accession, "not compared"),
            url=filing_url(company.cik, f.accession),
        ) for f in reversed(timeline.filings)],
        thresholds=TimelineThresholds(min_delta=engine.MIN_DELTA,
                                      min_ratio=engine.MIN_RATIO,
                                      carried_over=engine.CARRIED_OVER),
        categories=categories, total=len(events), withheld=len(withheld),
        events=[entry(e, forms) for e in events[:limit]],
    )
