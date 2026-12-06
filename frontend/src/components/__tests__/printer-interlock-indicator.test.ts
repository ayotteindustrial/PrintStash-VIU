import { describe, expect, it } from "vitest";
import { interlockLabel } from "@/components/printer-interlock-indicator";
import type { PrinterInterlock } from "@/types/printers";

const base: PrinterInterlock = {
  enabled: true,
  controller_online: true,
  door_open: false,
  print_enabled: false,
};

describe("VIU interlock status", () => {
  it("explains required door access", () => {
    expect(interlockLabel(base)).toBe("Open and close door before printing");
  });
  it("indicates authorized clearance", () => {
    expect(interlockLabel({ ...base, print_enabled: true })).toBe("Door access confirmed");
  });
  it("prioritizes an open door", () => {
    expect(interlockLabel({ ...base, door_open: true, print_enabled: true })).toContain("blocked");
  });
  it("does not present stale clearance as ready", () => {
    expect(interlockLabel({ ...base, print_enabled: true }, true)).toBe("Door controller unavailable");
  });
  it("indicates a reserved start", () => {
    expect(interlockLabel({ ...base, start_pending: true })).toBe("Print start pending");
  });
});
