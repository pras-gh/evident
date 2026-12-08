"use client";

import { useEffect, useState } from "react";
import { resubscribeAlerts, unsubscribeAlerts } from "@/lib/client-api";

type State = "working" | "off" | "on" | "bad";

/** An email's unsubscribe link: one click turns email alerts off, signed in or
 *  not, and the undo is right there. The POST is made here, not on the link's
 *  GET, because mail scanners open links without anyone clicking them. */
export function Unsubscribe({ token }: { token: string | null }) {
  const [state, setState] = useState<State>(token ? "working" : "bad");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!token) return;
    let live = true;
    unsubscribeAlerts(token)
      .then(() => live && setState("off"))
      .catch(() => live && setState("bad"));
    return () => { live = false; };
  }, [token]);

  async function undo() {
    if (!token) return;
    setBusy(true);
    try {
      await resubscribeAlerts(token);
      setState("on");
    } catch {
      setState("bad");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="unsub" role="status" aria-live="polite">
      {state === "working" && <p>Unsubscribing…</p>}
      {state === "off" && (
        <>
          <h1>You&rsquo;re unsubscribed</h1>
          <p>Parallx won&rsquo;t email you about new filings. They still show on your home page
            when you sign in.</p>
          <button type="button" className="btn-ghost" disabled={busy} onClick={undo}>
            {busy ? "Turning them back on…" : "Undo — keep emailing me"}
          </button>
        </>
      )}
      {state === "on" && (
        <>
          <h1>Email alerts are back on</h1>
          <p>Change when they come in your <a href="/account#alerts">account settings</a>.</p>
        </>
      )}
      {state === "bad" && (
        <>
          <h1>That link didn&rsquo;t work</h1>
          <p>Turn email alerts off in your <a href="/account#alerts">account settings</a> instead.</p>
        </>
      )}
    </div>
  );
}
