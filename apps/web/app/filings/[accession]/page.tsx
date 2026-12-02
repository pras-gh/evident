import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { AppHeader } from "@/components/brand/AppHeader";
import { ApiFailure, getFiling } from "@/lib/api";
import { filingSaid, inApp } from "@/lib/alerts";
import type { AlertFiling } from "@/lib/types";

export const dynamic = "force-dynamic";

type Params = Promise<{ accession: string }>;

export async function generateMetadata({ params }: { params: Params }): Promise<Metadata> {
  const { accession } = await params;
  return { title: `Filing ${accession} — Parallx` };
}

/** One filing, as its alert states it: what was filed, when EDGAR accepted it
 *  and which trading session that was, and what changed — each change with
 *  the paragraph that shows it, or nothing. Where an alert's link goes. */
export default async function FilingPage({ params }: { params: Params }) {
  const { accession } = await params;
  let f: AlertFiling;
  try {
    f = await getFiling(accession);
  } catch (e) {
    if (e instanceof ApiFailure && (e.status === 404 || e.status === 422)) notFound();
    if (e instanceof ApiFailure && e.status === 403) {
      const ticker = (e.body?.ticker as string | undefined) ?? null;
      return (
        <>
          <AppHeader />
          <main className="doc">
            <h1>Research {ticker ?? "this company"} to open its filings</h1>
            <p>{(e.body?.message as string | undefined) ??
              "This filing belongs to a company you haven't researched."}</p>
            {ticker && <p><a href={`/search?q=${encodeURIComponent(ticker)}`}>Research {ticker}</a></p>}
          </main>
        </>
      );
    }
    throw e;
  }
  const ch = f.changes;
  const t = f.ticker.toLowerCase();
  return (
    <>
      <AppHeader />
      <main className="doc fl">
        <p className="eyebrow">{f.company} · {f.form_type}</p>
        <h1>{filingSaid(f)}</h1>
        <dl className="fl-facts">
          <div><dt>Accepted by EDGAR</dt><dd>{f.accepted_label}</dd></div>
          <div><dt>Trading session</dt><dd>{f.session.label}</dd></div>
          {f.items.length > 0 && <div><dt>Items</dt><dd>{f.items.join(", ")}</dd></div>}
          {f.report_date && <div><dt>Period</dt><dd>ended {f.report_date}</dd></div>}
          <div><dt>Accession</dt><dd><code>{f.accession}</code></dd></div>
        </dl>

        <h2>What changed</h2>
        {ch && ch.items.length > 0 ? (
          <ul className="fl-changes">
            {ch.items.map((c) => (
              <li key={`${c.kind}:${c.topic}`}>
                <p><b>{c.title}.</b> <span className="fl-sum">{c.summary}</span></p>
                <blockquote>&ldquo;{c.quote}&rdquo;{c.page ? ` (p. ${c.page})` : ""}</blockquote>
                <a href={inApp(c.evidence_url)}>See the paragraph</a>
              </li>
            ))}
          </ul>
        ) : (
          <p>{ch?.note ?? "Nothing Parallx can cite yet."}</p>
        )}

        <p className="fl-links">
          <a href={`/memory/${t}`}>{f.ticker} in Parallx</a>
          <a href={`/timeline/${t}`}>Timeline</a>
          <a href={f.edgar_url} rel="noopener noreferrer" target="_blank">On EDGAR</a>
        </p>
        <p className="fl-fine">
          Parallx says what was filed and what changed, with the paragraph that shows each change.
          It is not investment advice.
        </p>
      </main>
    </>
  );
}
