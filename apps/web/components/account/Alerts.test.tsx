/**
 * Filing alerts in /account, and the one-click unsubscribe an email links to.
 * What a plan gives — as filed, or the daily digest — comes from the API; the
 * settings only show it, and save what the person changes.
 */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AlertSettings } from "@/lib/types";

const saveAlertSettings = vi.fn();
const unsubscribeAlerts = vi.fn();
const resubscribeAlerts = vi.fn();
vi.mock("@/lib/client-api", async (orig) => ({
  ...(await orig<typeof import("@/lib/client-api")>()),
  saveAlertSettings: (...a: unknown[]) => saveAlertSettings(...a),
  unsubscribeAlerts: (...a: unknown[]) => unsubscribeAlerts(...a),
  resubscribeAlerts: (...a: unknown[]) => resubscribeAlerts(...a),
}));

import { RequestFailed } from "@/lib/client-api";
import { AlertSettingsForm } from "./AlertSettings";
import { Unsubscribe } from "./Unsubscribe";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
const flush = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

const settings = (over: Partial<AlertSettings> = {}): AlertSettings => ({
  enabled: true, mode: "digest", digest_time: "07:00", timezone: "America/New_York",
  next_digest_at: "2026-12-10T12:00:00+00:00", last_digest_at: null,
  email: "you@example.com", email_problem: null, sent: {}, ...over,
});

describe("alert settings", () => {
  it("on Free, set the digest's time and zone", async () => {
    saveAlertSettings.mockResolvedValue(settings({
      digest_time: "18:30", timezone: "Europe/Berlin",
      next_digest_at: "2026-12-10T17:30:00+00:00" }));
    render(<AlertSettingsForm initial={settings()} />);
    expect(screen.getByText(/Once a day, an email lists what the companies you research filed/))
      .toBeTruthy();
    const save = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Digest time"), { target: { value: "18:30" } });
    fireEvent.change(screen.getByLabelText("Time zone"), { target: { value: "Europe/Berlin" } });
    fireEvent.click(save);
    await flush();
    expect(saveAlertSettings).toHaveBeenCalledWith({ digest_time: "18:30",
                                                     timezone: "Europe/Berlin" });
    expect(screen.getByRole("status").textContent).toMatch(/^Saved\. Next digest: Thu, 6:30\sPM/);
  });

  it("on Iix and IIx, alerts come as filed: no digest to set", () => {
    render(<AlertSettingsForm initial={settings({ mode: "instant", next_digest_at: null })} />);
    expect(screen.getByText(/emailed to you as EDGAR accepts it/)).toBeTruthy();
    expect(screen.queryByLabelText("Digest time")).toBeNull();
  });

  it("turn email alerts off and back on", async () => {
    saveAlertSettings.mockResolvedValueOnce(settings({ enabled: false, next_digest_at: null }));
    render(<AlertSettingsForm initial={settings()} />);
    fireEvent.click(screen.getByRole("checkbox"));
    await flush();
    expect(saveAlertSettings).toHaveBeenCalledWith({ enabled: false });
    expect(screen.getByRole("status").textContent)
      .toBe("Email alerts are off. New filings still show on your home page.");
    expect((screen.getByLabelText("Digest time") as HTMLInputElement).disabled).toBe(true);
    saveAlertSettings.mockResolvedValueOnce(settings());
    fireEvent.click(screen.getByRole("checkbox"));
    await flush();
    expect(screen.getByRole("status").textContent)
      .toMatch(/^Email alerts are on, to you@example\.com\. Next digest: Thu, 7:00/);
  });

  it("say what went wrong", async () => {
    saveAlertSettings.mockRejectedValue(
      new RequestFailed(422, "unknown_timezone", "Nowhere is not a time zone."));
    render(<AlertSettingsForm initial={settings()} />);
    fireEvent.change(screen.getByLabelText("Digest time"), { target: { value: "08:00" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await flush();
    expect(screen.getByRole("status").textContent).toBe("Nowhere is not a time zone.");
  });

  it("say when an address can't be emailed", () => {
    render(<AlertSettingsForm initial={settings({ email_problem: "email_unverified" })} />);
    expect(screen.getByRole("alert").textContent).toMatch(/Alerts go only to a verified address/);
  });

  it("are not advice, and say so", () => {
    render(<AlertSettingsForm initial={settings()} />);
    expect(screen.getByText(/They are not investment advice\./)).toBeTruthy();
  });
});

describe("one-click unsubscribe", () => {
  it("unsubscribes on arrival, and undoes it", async () => {
    unsubscribeAlerts.mockResolvedValue({ enabled: false });
    resubscribeAlerts.mockResolvedValue({ enabled: true });
    render(<Unsubscribe token="tok_123456789012345678901" />);
    await flush();
    expect(unsubscribeAlerts).toHaveBeenCalledWith("tok_123456789012345678901");
    expect(screen.getByRole("heading").textContent).toBe("You’re unsubscribed");
    fireEvent.click(screen.getByRole("button", { name: "Undo — keep emailing me" }));
    await flush();
    expect(resubscribeAlerts).toHaveBeenCalledWith("tok_123456789012345678901");
    expect(screen.getByRole("heading").textContent).toBe("Email alerts are back on");
  });

  it("without a good link, points to the settings", async () => {
    unsubscribeAlerts.mockRejectedValue(new RequestFailed(404, "unknown_token", "no"));
    render(<Unsubscribe token="tok_unknown_000000000000" />);
    await flush();
    expect(screen.getByRole("heading").textContent).toBe("That link didn’t work");
    cleanup();
    render(<Unsubscribe token={null} />);
    expect(unsubscribeAlerts).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: "account settings" }).getAttribute("href"))
      .toBe("/account#alerts");
  });
});
