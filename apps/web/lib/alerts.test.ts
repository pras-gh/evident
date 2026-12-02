/**
 * Filing alerts in words: the same sentence the email's subject uses, the
 * session in short, when the next digest comes, and links made from APP_URL
 * kept inside this app.
 */
import { describe, expect, it } from "vitest";
import { digestWhen, filingSaid, inApp, sessionShort } from "./alerts";

describe("filing alerts in words", () => {
  it("say what was filed as the email does", () => {
    expect(filingSaid({ ticker: "NVDA", form_type: "8-K", form_name: "current report",
                        about: "results of operations" }))
      .toBe("NVDA filed an 8-K (current report): results of operations");
    expect(filingSaid({ ticker: "MSFT", form_type: "10-Q", form_name: "quarterly report",
                        about: "for the period ended 2026-09-30" }))
      .toBe("MSFT filed a 10-Q (quarterly report) for the period ended 2026-09-30");
    expect(filingSaid({ ticker: "SAP", form_type: "20-F", form_name: "annual report",
                        about: null }))
      .toBe("SAP filed a 20-F (annual report)");
  });

  it("name the session briefly", () => {
    expect(["overnight", "premarket", "regular", "after_hours", "pause", "closed"]
      .map(sessionShort))
      .toEqual(["Overnight", "Pre-market", "Market hours", "After-hours", "Between sessions",
                "Market closed"]);
  });

  it("say when the digest comes in its own zone", () => {
    const at = "2026-12-10T12:00:00+00:00";
    expect(digestWhen(at, "America/New_York")).toMatch(/^Thu, 7:00\sAM EST$/);
    expect(digestWhen(at, "Asia/Kolkata")).toMatch(/^Thu, 5:30\sPM/);
    expect(digestWhen(at, "Not/AZone")).toBe(new Date(at).toUTCString());
  });

  it("keep the API's absolute links inside this app", () => {
    expect(inApp("http://app.test/evidence/7?cite=7%3Ap3&entity=h20"))
      .toBe("/evidence/7?cite=7%3Ap3&entity=h20");
    expect(inApp("/filings/0001045810-26-000201")).toBe("/filings/0001045810-26-000201");
  });
});
