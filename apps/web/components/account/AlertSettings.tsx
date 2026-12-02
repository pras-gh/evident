"use client";

import { useMemo, useState } from "react";
import { RequestFailed, saveAlertSettings } from "@/lib/client-api";
import { digestWhen } from "@/lib/alerts";
import type { AlertSettings } from "@/lib/types";

/** The zones to choose from: the browser's list, with the saved one and the
 *  browser's own always in it. */
function zoneList(...always: (string | null)[]): string[] {
  let all: string[] = [];
  try {
    all = (Intl as unknown as { supportedValuesOf?: (k: string) => string[] })
      .supportedValuesOf?.("timeZone") ?? [];
  } catch { /* an older browser: the saved zone and the browser's */ }
  return Array.from(new Set([...always.filter((z): z is string => !!z), ...all])).sort();
}

function browserZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch {
    return null;
  }
}

/** Filing alerts by email: on or off, and on Free the daily digest's time and
 *  time zone. What the plan gives — as filed, or a digest — is the API's to
 *  say; this only shows it. */
export function AlertSettingsForm({ initial }: { initial: AlertSettings }) {
  const [s, setS] = useState(initial);
  const [time, setTime] = useState(initial.digest_time);
  const [zone, setZone] = useState(initial.timezone);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const local = useMemo(browserZone, []);
  const zones = useMemo(() => zoneList(initial.timezone, local), [initial.timezone, local]);
  const digest = s.mode === "digest";
  const dirty = time !== s.digest_time || zone !== s.timezone;

  async function save(body: Parameters<typeof saveAlertSettings>[0], said: (n: AlertSettings) => string) {
    setBusy(true);
    setMsg(null);
    try {
      const next = await saveAlertSettings(body);
      setS(next);
      setTime(next.digest_time);
      setZone(next.timezone);
      setMsg(said(next));
    } catch (e) {
      setMsg(e instanceof RequestFailed ? e.message : "That didn't save. Try again.");
    } finally {
      setBusy(false);
    }
  }
  const nextDigest = (n: AlertSettings) => n.mode === "digest" && n.enabled && n.next_digest_at
    ? ` Next digest: ${digestWhen(n.next_digest_at, n.timezone)}.` : "";

  return (
    <div className="al">
      <p className="acct-note">
        {digest
          ? <>Once a day, an email lists what the companies you research filed since the last one:
              each filing, when EDGAR accepted it, the trading session that was, and what changed
              where Parallx can cite the paragraph. <a href="/pricing">Iix and IIx</a> email each
              filing as it&rsquo;s filed.</>
          : <>Each new filing by a company you research is emailed to you as EDGAR accepts it:
              what was filed, when, the trading session that was, and what changed where Parallx
              can cite the paragraph.</>}
      </p>
      {s.email_problem === "no_email" && (
        <p className="acct-warn" role="alert">
          Your account has no email address, so alerts can&rsquo;t be emailed. New filings still
          show on your home page.
        </p>
      )}
      {s.email_problem === "email_unverified" && (
        <p className="acct-warn" role="alert">
          Alerts go only to a verified address. Sign in again with your email link or Google to
          verify {s.email}.
        </p>
      )}
      <label className="al-toggle">
        <input type="checkbox" checked={s.enabled} disabled={busy}
               onChange={(e) => {
                 const on = e.target.checked;
                 save({ enabled: on }, (n) => on
                   ? `Email alerts are on${s.email ? `, to ${s.email}` : ""}.${nextDigest(n)}`
                   : "Email alerts are off. New filings still show on your home page.");
               }} />
        <span>Email me about new filings{s.email ? <> at <b>{s.email}</b></> : null}</span>
      </label>
      {digest && (
        <form className="al-digest" onSubmit={(e) => {
          e.preventDefault();
          save({ digest_time: time, timezone: zone }, (n) => `Saved.${nextDigest(n)}`);
        }}>
          <label className="al-field">
            <span>Digest time</span>
            <input type="time" value={time} step={60} required disabled={busy || !s.enabled}
                   onChange={(e) => setTime(e.target.value)} />
          </label>
          <label className="al-field">
            <span>Time zone</span>
            <select value={zone} disabled={busy || !s.enabled}
                    onChange={(e) => setZone(e.target.value)}>
              {zones.map((z) => <option key={z} value={z}>{z.replaceAll("_", " ")}</option>)}
            </select>
          </label>
          <button type="submit" className="btn-ghost" disabled={busy || !s.enabled || !dirty}>
            {busy ? "Saving…" : "Save"}
          </button>
          {local && local !== zone && s.enabled && (
            <button type="button" className="auth-link" disabled={busy}
                    onClick={() => setZone(local)}>
              Use my time zone ({local.replaceAll("_", " ")})
            </button>
          )}
        </form>
      )}
      <p className="acct-note al-fine">
        Alerts say what was filed and what changed. They are not investment advice. Every email
        has a one-click unsubscribe.
      </p>
      <p role="status" aria-live="polite" className="acct-msg">{msg}</p>
    </div>
  );
}
