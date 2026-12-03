/** Kiosk inactivity is measured from the last trusted physical interaction. */
export const KIOSK_IDLE_MS = 180_000;
export const KIOSK_RENEW_MS = 30_000;
export const KIOSK_DEADLINE_KEY = "printstash.viu.deadline";

export class KioskIdle {
  deadline: number;
  lastActivity = 0;
  lastRenewed = 0;

  constructor(now: number, savedDeadline?: number) {
    this.deadline =
      savedDeadline !== undefined && Number.isFinite(savedDeadline)
        ? Math.min(savedDeadline, now + KIOSK_IDLE_MS)
        : now + KIOSK_IDLE_MS;
  }

  reset(now: number) {
    this.deadline = now + KIOSK_IDLE_MS;
    this.lastActivity = 0;
    this.lastRenewed = 0;
  }

  expired(now: number) {
    return now >= this.deadline;
  }

  activity(now: number, trusted: boolean) {
    if (!trusted || this.expired(now)) return false;
    this.lastActivity = now;
    this.deadline = now + KIOSK_IDLE_MS;
    return true;
  }

  shouldRenew(now: number) {
    return (
      !this.expired(now) &&
      this.lastActivity > this.lastRenewed &&
      now - this.lastRenewed >= KIOSK_RENEW_MS
    );
  }
}
