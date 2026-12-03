/*
 * A kiosk session must expire without physical activity, including after reload.
 * Renewal cannot resurrect an expired session or treat synthetic events as activity.
 */

import { describe, expect, it } from "vitest";
import { KioskIdle, KIOSK_IDLE_MS } from "@/lib/kiosk-idle";

describe("kiosk inactivity", () => {
  const start = 1_000_000;

  it("expires at exactly three minutes without physical interaction", () => {
    const idle = new KioskIdle(start);
    expect(idle.expired(start + KIOSK_IDLE_MS - 1)).toBe(false);
    expect(idle.expired(start + KIOSK_IDLE_MS)).toBe(true);
    expect(idle.shouldRenew(start + 30_000)).toBe(false);
  });

  it("extends the deadline only for trusted activity", () => {
    const idle = new KioskIdle(start);
    expect(idle.activity(start + 60_000, false)).toBe(false);
    expect(idle.deadline).toBe(start + 180_000);
    expect(idle.activity(start + 90_000, true)).toBe(true);
    expect(idle.deadline).toBe(start + 270_000);
    expect(idle.expired(start + 180_000)).toBe(false);
  });

  it("does not resurrect an expired session", () => {
    const idle = new KioskIdle(start);
    expect(idle.activity(start + 180_000, true)).toBe(false);
    expect(idle.expired(start + 180_000)).toBe(true);
  });

  it("rate limits activity-driven renewals", () => {
    const idle = new KioskIdle(start);
    idle.activity(start + 1000, true);
    expect(idle.shouldRenew(start + 1000)).toBe(true);
    idle.lastRenewed = idle.lastActivity;
    expect(idle.shouldRenew(start + 40_000)).toBe(false);
    idle.activity(start + 2000, true);
    expect(idle.shouldRenew(start + 30_999)).toBe(false);
    expect(idle.shouldRenew(start + 31_000)).toBe(true);
  });

  it("preserves the idle deadline on reload", () => {
    const idle = new KioskIdle(start + 60_000, start + 180_000);
    expect(idle.expired(start + 180_000)).toBe(true);
    expect(new KioskIdle(start + 200_000, start + 180_000).expired(start + 200_000)).toBe(true);
  });

  it("starts a fresh timer on account switch", () => {
    const idle = new KioskIdle(start);
    idle.activity(start + 2000, true);
    idle.reset(start + 60_000);
    expect(idle.deadline).toBe(start + 240_000);
    expect(idle.shouldRenew(start + 60_000)).toBe(false);
  });
});
