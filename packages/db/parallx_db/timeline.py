"""A company's timeline, loaded from the database: what changed between its
filings, and the paragraph that shows each change.

Sync, over a `Session`, so the API (`GET /v1/company/{ticker}/timeline`,
through `AsyncSession.run_sync`) and the alert worker (what changed in a new
filing) read it the same way. The comparing is `parallx_graph.timeline`'s,
which is pure; this only gathers what it compares.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from parallx_graph import timeline as engine

from .models import Chunk, Document, Entity, EntityMention


def load_timeline(db: Session, company_id: int) -> engine.Timeline:
    from parallx_parser.anchors import paragraph_page, split_chunk

    documents = db.execute(
        select(Document).where(Document.company_id == company_id)).scalars().all()
    filings = [engine.Filing(document_id=d.id, accession=d.accession,
                             form_type=d.form_type, filed_at=d.filed_at,
                             fiscal_period=d.fiscal_period, page_count=d.page_count)
               for d in documents]

    topics = [engine.Topic(entity_id=e.id, slug=e.slug, name=e.name,
                           entity_type=e.entity_type)
              for e in db.execute(
                  select(Entity).where(Entity.company_id == company_id)).scalars()]

    rows = db.execute(
        select(EntityMention.id, EntityMention.entity_id, EntityMention.document_id,
               EntityMention.chunk_id, EntityMention.paragraph_id, EntityMention.page,
               EntityMention.quote, EntityMention.confidence)
        .join(Entity, Entity.id == EntityMention.entity_id)
        .where(Entity.company_id == company_id)).all()

    # Paragraph text, so evidence for an expansion can be a paragraph that is
    # new this year rather than one carried over unchanged. Only the chunks
    # something cites are read.
    chunk_ids = {r.chunk_id for r in rows if r.chunk_id is not None}
    texts: dict[tuple[int, str | None], str] = {}
    if chunk_ids:
        for c in db.execute(
                select(Chunk.id, Chunk.text, Chunk.paragraph_ids, Chunk.page_number)
                .where(Chunk.id.in_(chunk_ids))).all():
            paragraphs = split_chunk(c.text, c.paragraph_ids, c.page_number)
            if paragraphs is None:
                texts[(c.id, None)] = c.text
            else:
                texts.update(((c.id, p.paragraph_id), p.text) for p in paragraphs)

    mentions = [engine.Mention(
        entity_id=r.entity_id, document_id=r.document_id, chunk_id=r.chunk_id,
        paragraph_id=r.paragraph_id,
        # the paragraph's own page, as the evidence resolver reports it
        page=paragraph_page(r.paragraph_id, r.page),
        quote=r.quote, confidence=r.confidence, mention_id=r.id,
        text=(texts.get((r.chunk_id, r.paragraph_id)) or texts.get((r.chunk_id, None))
              if r.chunk_id is not None else None),
    ) for r in rows]

    # Each filing's whole text, so a topic is reported new or dropped only when
    # the text bears it out, not merely because extraction named it
    # differently in one of the two years.
    parts: dict[int, list[str]] = {}
    for r in db.execute(
            select(Chunk.document_id, Chunk.text)
            .join(Document, Document.id == Chunk.document_id)
            .where(Document.company_id == company_id)
            .order_by(Chunk.document_id, Chunk.ordinal)).all():
        parts.setdefault(r.document_id, []).append(r.text)
    full_text = {doc: "\n\n".join(chunks) for doc, chunks in parts.items()}

    return engine.build_timeline(filings, topics, mentions, full_text)
