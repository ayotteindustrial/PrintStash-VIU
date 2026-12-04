"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import {
  getUser,
  isLoggedIn,
  storeLogin,
  clearLogin,
  onAuthChange,
  type StoredUser,
} from "@/lib/auth-store";
import { login as apiLogin, logout as apiLogout, getMe } from "@/lib/api";
import { AuthContext, type AuthApi } from "@/lib/auth-context";
import {
  getSessionVersion,
  requireSessionVersion,
  withSessionRequest,
  type SessionRequest,
} from "@/lib/session-transport";
import { markStartup } from "@/lib/startup-timing";
import { KioskIdle, KIOSK_DEADLINE_KEY } from "@/lib/kiosk-idle";

const SERVER_AUTH_API: AuthApi = { login: apiLogin, logout: apiLogout, getMe };

type RfidEndpoint = "pending" | "exchange" | "keepalive" | "logout";

interface RfidExchangeRequest {
  ticket: string;
}

async function readRfidTicket(response: Response): Promise<string | null> {
  const value: unknown = await response.json();
  if (!(value instanceof Object) || !("ticket" in value)) return null;
  const ticket = value.ticket;
  if (ticket === null || String(ticket) !== ticket) return null;
  const decoded = String(ticket);
  return /^[A-Za-z0-9_-]{32,128}$/.test(decoded) ? decoded : null;
}

async function readRfidUser(response: Response): Promise<StoredUser | null> {
  const value: unknown = await response.json();
  if (!(value instanceof Object) || !("user" in value)) return null;
  const user = value.user;
  if (
    !(user instanceof Object) ||
    !("id" in user) ||
    !Number.isInteger(user.id) ||
    Number(user.id) <= 0 ||
    !("username" in user) ||
    String(user.username) !== user.username ||
    !String(user.username) ||
    !("is_superuser" in user) ||
    user.is_superuser !== false ||
    !("email" in user) ||
    (user.email !== null && String(user.email) !== user.email)
  ) {
    return null;
  }
  return {
    id: Number(user.id),
    username: String(user.username),
    email: user.email === null ? null : String(user.email),
    is_superuser: false,
  };
}

export function AuthProvider({
  children,
  api = SERVER_AUTH_API,
  boundary = "private",
}: {
  children: React.ReactNode;
  api?: AuthApi;
  boundary?: "private" | "entry";
}) {
  const version = useSyncExternalStore(onAuthChange, getSessionVersion, getSessionVersion);
  const [user, setUser] = useState<StoredUser | null>(null);
  // Only a stored login has a session worth confirming with `getMe`; with no
  // stored login there is nothing to await, so the provider is ready at once.
  const [loading, setLoading] = useState(isLoggedIn);

  const epoch = useRef(0);
  const active = useRef(new Set<AbortController>());
  const run = useCallback(
    async <T,>(operation: (request: SessionRequest) => Promise<T>, signal?: AbortSignal) => {
      const controller = new AbortController();
      const cancel = () => controller.abort(signal?.reason);
      if (signal?.aborted) cancel();
      else signal?.addEventListener("abort", cancel, { once: true });
      active.current.add(controller);
      try {
        return await withSessionRequest(operation, controller.signal);
      } finally {
        active.current.delete(controller);
        signal?.removeEventListener("abort", cancel);
      }
    },
    [],
  );

  useEffect(() => {
    epoch.current++;
    const dispose = () => {
      epoch.current++;
      for (const controller of active.current)
        controller.abort(new DOMException("auth_provider_disposed", "AbortError"));
    };
    let alive = true;
    let checking = true;
    const off = onAuthChange(() => {
      checking = false;
      setLoading(false);
      setUser(getUser());
    });

    if (!isLoggedIn())
      return () => {
        off();
        dispose();
      };

    run((request) => api.getMe({ signal: request.signal }))
      .then((u) => {
        if (!alive || !checking) return;
        const stored: StoredUser = {
          id: u.id,
          username: u.username,
          email: u.email,
          is_superuser: u.is_superuser,
        };
        checking = false;
        storeLogin("", stored, { silent: true });
        markStartup("session-validated");
        setUser(stored);
      })
      .catch(() => {
        if (!alive || !checking) return;
        clearLogin();
      })
      .finally(() => {
        if (alive) setLoading(false);
      });

    return () => {
      alive = false;
      off();
      dispose();
    };
  }, [api, run]);

  const login = useCallback(
    async (
      username: string,
      password: string,
      remember_me: boolean = false,
      signal?: AbortSignal,
    ) => {
      if (signal?.aborted) throw signal.reason;
      clearLogin();
      setUser(null);
      const version = getSessionVersion();
      const started = epoch.current;
      try {
        const { token, me } = await run(async (request) => {
          const token = await api.login(
            { username, password, remember_me },
            { signal: request.signal },
          );
          request.assertCurrent();
          const me = await api.getMe({ signal: request.signal });
          request.assertCurrent();
          return { token, me };
        }, signal);
        requireSessionVersion(version);
        if (signal?.aborted) throw signal.reason;
        if (started !== epoch.current)
          throw new DOMException("auth_provider_disposed", "AbortError");
        const stored: StoredUser = {
          id: me.id,
          username: me.username,
          email: me.email,
          is_superuser: me.is_superuser,
        };
        // This verified publication intentionally starts the next session incarnation.
        storeLogin(token.access_token, stored);
        setUser(stored);
      } catch (error) {
        if (
          version === getSessionVersion() &&
          !signal?.aborted &&
          started === epoch.current &&
          !(error instanceof Error && error.name === "AbortError")
        )
          clearLogin();
        throw error;
      }
    },
    [api, run],
  );

  const logout = useCallback(async () => {
    clearLogin();
    setUser(null);
    await run((request) => api.logout({ signal: request.signal }));
  }, [api, run]);

  // One serial request loop per kiosk; normal remote sessions are unchanged.
  useEffect(() => {
    if (api !== SERVER_AUTH_API) return;
    if (!["127.0.0.1", "localhost"].includes(window.location.hostname)) return;
    if (sessionStorage.getItem("printstash.viu.kiosk") !== "1") return;
    const secret = sessionStorage.getItem("printstash.viu.rfidSecret");
    if (!secret || secret.length < 32) return;
    const controller = new AbortController();
    const headers = { "X-RFID-Secret": secret };
    const cardKey = "printstash.viu.rfidSession";
    const saved = sessionStorage.getItem(KIOSK_DEADLINE_KEY);
    const idle = new KioskIdle(Date.now(), saved === null ? undefined : Number(saved));
    let stopped = false;
    let timer: number | undefined;
    const persist = () => sessionStorage.setItem(KIOSK_DEADLINE_KEY, String(idle.deadline));
    const events = ["pointerdown", "pointermove", "keydown", "touchstart", "wheel"];
    const activity = (event: Event) => {
      if (getUser() && idle.activity(Date.now(), event.isTrusted)) persist();
    };
    for (const event of events) {
      window.addEventListener(event, activity, { passive: true, capture: true });
    }
    const off = onAuthChange(() => {
      idle.reset(Date.now());
      persist();
      if (!getUser()) sessionStorage.removeItem(cardKey);
    });
    const request = (path: RfidEndpoint, body?: RfidExchangeRequest, reason?: string) => {
      const requestHeaders = new Headers(headers);
      if (body !== undefined) requestHeaders.set("Content-Type", "application/json");
      return fetch("/api/v1/auth/rfid/" + path + (reason ? "?reason=" + reason : ""), {
        method: path === "pending" ? "GET" : "POST",
        headers: requestHeaders,
        credentials: "same-origin",
        cache: "no-store",
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(4000)]),
      });
    };
    const exitSession = async (reason = "invalid") => {
      stopped = true;
      try {
        await request("logout", undefined, reason);
      } finally {
        sessionStorage.removeItem(cardKey);
        sessionStorage.removeItem(KIOSK_DEADLINE_KEY);
        clearLogin();
        window.location.replace("/login");
      }
    };
    const poll = async () => {
      try {
        const current = getUser();
        if (current && idle.expired(Date.now())) {
          await exitSession("timeout");
          return;
        }
        const pending = await request("pending");
        if (stopped || !pending.ok) return;
        const ticket = await readRfidTicket(pending);
        if (ticket && !stopped) {
          // The server returns
          // the verified identity in the same response as the new session.
          const exchange = await request("exchange", { ticket });
          if (stopped || !exchange.ok) return;
          const me = await readRfidUser(exchange).catch(() => null);
          if (stopped) return;
          if (!me) {
            await exitSession();
            return;
          }
          stopped = true;
          storeLogin("", me);
          sessionStorage.setItem(cardKey, String(me.id));
          idle.reset(Date.now());
          persist();
          window.location.replace("/");
          return;
        }
        // Only an RFID-issued session is renewable. Password sessions still
        // receive the same local inactivity timeout.
        if (
          current &&
          sessionStorage.getItem(cardKey) === String(current.id) &&
          idle.shouldRenew(Date.now())
        ) {
          const sentActivity = idle.lastActivity;
          const renewal = await request("keepalive");
          if (renewal.ok) idle.lastRenewed = sentActivity;
          else if (renewal.status === 401 || renewal.status === 403) await exitSession();
        }
      } catch {
        // Temporary connection failures are retried; the server token expires
        // independently if the browser cannot renew it.
      } finally {
        if (!stopped) timer = window.setTimeout(() => void poll(), 1000);
      }
    };
    void poll();
    return () => {
      stopped = true;
      controller.abort();
      off();
      if (timer !== undefined) window.clearTimeout(timer);
      for (const event of events) window.removeEventListener(event, activity, true);
    };
  }, [api, boundary]);

  const refresh = useCallback(
    async (signal?: AbortSignal) => {
      const version = getSessionVersion();
      const started = epoch.current;
      try {
        const me = await run((request) => api.getMe({ signal: request.signal }), signal);
        requireSessionVersion(version);
        if (signal?.aborted) throw signal.reason;
        if (started !== epoch.current)
          throw new DOMException("auth_provider_disposed", "AbortError");
        const stored: StoredUser = {
          id: me.id,
          username: me.username,
          email: me.email,
          is_superuser: me.is_superuser,
        };
        storeLogin("", stored, { silent: true });
        setUser(stored);
      } catch (error) {
        if (
          version === getSessionVersion() &&
          !signal?.aborted &&
          started === epoch.current &&
          !(error instanceof Error && error.name === "AbortError")
        ) {
          clearLogin();
          setUser(null);
        }
        throw error;
      }
    },
    [api, run],
  );

  return (
    <AuthContext.Provider
      key={boundary === "private" ? `private:${version}` : "entry"}
      value={{ user, loading, login, logout, refresh }}
    >
      {children}
    </AuthContext.Provider>
  );
}
