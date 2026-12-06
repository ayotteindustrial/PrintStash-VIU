import { useSyncExternalStore } from "react";
import { useQuery } from "@tanstack/react-query";
import { getPrinterStatus } from "@/lib/api/printers";
import { isLoggedIn, onAuthChange } from "@/lib/auth-store";
import { getSessionVersion } from "@/lib/session-transport";
import type { PrinterInterlock } from "@/types/printers";

export function interlockLabel(state: PrinterInterlock, failed = false): string {
  if (failed || !state.controller_online) return "Door controller unavailable";
  if (state.door_open) return "Door open — printing blocked";
  if (state.start_pending) return "Print start pending";
  if (state.unlock_allowed) return "Door unlocked — printing blocked";
  if (state.print_enabled) return "Door access confirmed";
  return "Open and close door before printing";
}

/** Site-specific status, absent when the VIU backend interlock is disabled. */
export function PrinterInterlockIndicator({ printerId }: { printerId: number }) {
  const sessionVersion = useSyncExternalStore(onAuthChange, getSessionVersion, getSessionVersion);
  const query = useQuery({
    queryKey: ["printers", printerId, "viu-interlock", sessionVersion],
    queryFn: ({ signal }) => getPrinterStatus(printerId, { signal }),
    enabled: isLoggedIn(),
    refetchInterval: (current) => current.state.data?.interlock?.enabled ? 1000 : false,
    refetchOnWindowFocus: true,
    retry: false,
  });
  const state = query.data?.interlock;
  if (!state?.enabled) return null;
  return (
    <span
      role="status"
      className="block max-w-full wrap-anywhere text-xs text-muted-foreground"
    >
      {interlockLabel(state, query.isError)}
    </span>
  );
}
