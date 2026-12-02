import type { MyFilings } from "@/lib/types";
import { ago } from "@/lib/format";
import { digestWhen, sessionShort } from "@/lib/alerts";

/** What the companies you research filed lately — the alerts, in the app.
 *  On Free, as the daily digest has it: up to the last digest time, with the
 *  filings since counted and held for the next one. The API decides that, not
 *  this page. */
export function YourFilings({ feed }: { feed: MyFilings }) {
  const digest = feed.mode === "digest";
  return (
    <section className="dash-mine yf" aria-labelledby="yf-h">
      <div className="yf-head">
        <h2 id="yf-h" className="dash-k">New filings by your companies</h2>
        <a className="yf-settings" href="/account#alerts">Alert settings</a>
      </div>
      <p className="dash-meta yf-mode">
        {digest
          ? `As your daily digest lists them: once a day, at ${feed.digest_time} ${feed.timezone}.`
          : "Each one is emailed to you as EDGAR accepts it."}
      </p>
      {feed.items.length ? (
        <ol className="jf-list yf-list">
          {feed.items.map((f) => (
            <li key={f.accession}>
              <a className="yf-row" href={`/filings/${f.accession}`}>
                <span className="jf-when">
                  <time dateTime={f.accepted_at} title={f.accepted_label}>{ago(f.accepted_at)}</time>
                </span>
                <span className="dir-tk">{f.ticker}</span>
                <span className="jf-form">{f.form_type}</span>
                <span className="jf-about">{f.about ?? f.form_name}</span>
                <span className="yf-session" title={f.session.label}>
                  {sessionShort(f.session.kind)}
                </span>
              </a>
            </li>
          ))}
        </ol>
      ) : (
        <p className="dash-meta">
          {feed.companies
            ? digest && feed.held
              ? "Nothing up to your last digest."
              : "Nothing filed in the last 30 days."
            : "Research a company, and its new filings show here."}
        </p>
      )}
      {digest && !!feed.held && (
        <p className="yf-held" role="note">
          {feed.held === 1 ? "1 more filing" : `${feed.held} more filings`} since — in your
          next digest{feed.next_digest_at
            ? `, ${digestWhen(feed.next_digest_at, feed.timezone)}` : ""}.{" "}
          <a href="/pricing">Iix and IIx</a> email each one as it&rsquo;s filed.
        </p>
      )}
    </section>
  );
}
