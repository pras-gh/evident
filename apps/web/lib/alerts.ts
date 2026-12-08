/** Filing alerts in words, as the emails put them. A plain module: server and
 *  client components share it. */
import type { AlertFiling } from "./types";

/** "NVDA filed an 8-K (current report): results of operations" — the same
 *  sentence as the email's subject (workers/alerts.py `said`). */
export function filingSaid(f: Pick<AlertFiling, "ticker" | "form_type" | "form_name" | "about">):
    string {
  const article = /^[8AEFHILMNORSX]/.test(f.form_type) ? "an" : "a";
  const tail = !f.about ? "" : /^(8-K|6-K)/.test(f.form_type) ? `: ${f.about}` : ` ${f.about}`;
  return `${f.ticker} filed ${article} ${f.form_type} (${f.form_name})${tail}`;
}

const SESSION_SHORT: Record<string, string> = {
  overnight: "Overnight",
  premarket: "Pre-market",
  regular: "Market hours",
  after_hours: "After-hours",
  pause: "Between sessions",
  closed: "Market closed",
};

/** "After-hours", for a list; the full label goes in a title. */
export function sessionShort(kind: string): string {
  return SESSION_SHORT[kind] ?? kind;
}

/** When the next digest comes, in the zone it is set in: "Thu, 7:00 AM EST". */
export function digestWhen(iso: string, timeZone: string): string {
  try {
    return new Intl.DateTimeFormat("en-US", {
      timeZone, weekday: "short", hour: "numeric", minute: "2-digit", timeZoneName: "short",
    }).format(new Date(iso));
  } catch {
    return new Date(iso).toUTCString();
  }
}

/** An absolute link the API built from APP_URL, as a path in this app: the
 *  same page, whatever origin the API thinks the app has. */
export function inApp(url: string): string {
  try {
    const u = new URL(url);
    return `${u.pathname}${u.search}${u.hash}`;
  } catch {
    return url;
  }
}
