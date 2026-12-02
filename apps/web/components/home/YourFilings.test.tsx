/**
 * The home page's list of new filings by the companies you research: on Free
 * as the daily digest has them, with what came since counted and held; on Iix
 * and IIx, everything. The API decides which; the list says so.
 */
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { AlertFiling, MyFilings } from "@/lib/types";
import { YourFilings } from "./YourFilings";

afterEach(cleanup);

const filing = (accession: string, over: Partial<AlertFiling> = {}): AlertFiling => ({
  accession, ticker: "NVDA", company: "NVIDIA CORP", cik: "0001045810", form_type: "8-K",
  form_name: "current report", about: "results of operations", items: ["2.02", "9.01"],
  report_date: null, accepted_at: "2026-12-09T21:05:00+00:00",
  accepted_label: "Wed 9 Dec 2026, 4:05 p.m. ET",
  session: { kind: "after_hours", label: "After-hours (4:00–8:00 p.m. ET)",
             trade_date: "2026-12-09" },
  url: `http://app.test/filings/${accession}`,
  edgar_url: `https://www.sec.gov/Archives/edgar/data/1045810/${accession}-index.htm`,
  changes: null, ...over,
});

const feed = (over: Partial<MyFilings> = {}): MyFilings => ({
  mode: "digest", items: [filing("0001045810-26-000201")], held: 0,
  listed_until: "2026-12-09T12:00:00+00:00", next_digest_at: "2026-12-10T12:00:00+00:00",
  digest_time: "07:00", timezone: "America/New_York", companies: 2, ...over,
});

describe("new filings by your companies", () => {
  it("on Free, lists the digest's and counts what waits for the next", () => {
    render(<YourFilings feed={feed({ held: 2 })} />);
    expect(screen.getByText(/As your daily digest lists them: once a day, at 07:00/))
      .toBeTruthy();
    const [row] = screen.getAllByRole("link", { name: /NVDA/ });
    expect(row.getAttribute("href")).toBe("/filings/0001045810-26-000201");
    expect(within(row).getByText("After-hours")).toBeTruthy();
    const held = screen.getByRole("note");
    expect(held.textContent).toMatch(/^2 more filings since — in your\s+next digest, Thu, 7:00/);
    expect(within(held).getByRole("link", { name: "Iix and IIx" }).getAttribute("href"))
      .toBe("/pricing");
  });

  it("on Iix and IIx, lists everything, as emailed", () => {
    render(<YourFilings feed={feed({ mode: "instant", held: null, next_digest_at: null,
                                     listed_until: null })} />);
    expect(screen.getByText("Each one is emailed to you as EDGAR accepts it.")).toBeTruthy();
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("says why it is empty", () => {
    const { rerender } = render(<YourFilings feed={feed({ items: [], companies: 0 })} />);
    expect(screen.getByText("Research a company, and its new filings show here.")).toBeTruthy();
    rerender(<YourFilings feed={feed({ items: [], held: 1 })} />);
    expect(screen.getByText("Nothing up to your last digest.")).toBeTruthy();
    rerender(<YourFilings feed={feed({ items: [], mode: "instant", held: null })} />);
    expect(screen.getByText("Nothing filed in the last 30 days.")).toBeTruthy();
  });
});
