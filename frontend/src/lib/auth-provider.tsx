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

const SERVER_AUTH_API: AuthApi = { login: apiLogin, logout: apiLogout, getMe };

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


  // Kiosk activity and login polling share one serial request loop, avoiding
  // simultaneous cookie renewal and card exchanges.
  useEffect(() => {
    if (api !== SERVER_AUTH_API) return;
    if (window.location.hostname !== "127.0.0.1" && window.location.hostname !== "localhost") return;
    if (sessionStorage.getItem("printstash.viu.kiosk") !== "1") return;
    const secret = sessionStorage.getItem("printstash.viu.rfidSecret");
    if (!secret || secret.length < 32) return;
    const controller = new AbortController();
    const headers = { "X-RFID-Secret": secret };
    const idleMs = 180_000;
    let deadline = Date.now() + idleMs;
    let lastRenewed = 0;
    let lastActivity = 0;
    let stopped = false;
    let timer: number | undefined;
    const events = ["pointerdown", "pointermove", "keydown", "touchstart", "wheel"];
    const activity = (event: Event) => {
      if (!event.isTrusted || !getUser() || Date.now() >= deadline) return;
      lastActivity = Date.now();
      deadline = lastActivity + idleMs;
    };
    for (const event of events)
      window.addEventListener(event, activity, { passive: true, capture: true });
    const off = onAuthChange(() => {
      deadline = Date.now() + idleMs;
      lastActivity = 0;
      lastRenewed = 0;
    });
    const request = (path: string, body?: object) =>
      fetch("/api/v1/auth/rfid/" + path, {
        method: body === undefined ? "GET" : "POST",
        headers: { ...headers, ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
        credentials: "same-origin",
        cache: "no-store",
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
      });
    const poll = async () => {
      try {
        const current = getUser();
        if (current && Date.now() >= deadline) {
          stopped = true;
          try {
            await logout();
          } finally {
            window.location.replace("/login");
          }
          return;
        }
        const pending = await request("pending");
        if (stopped || !pending.ok) return;
        const { ticket } = (await pending.json()) as { ticket: string | null };
        if (ticket && !stopped) {
          const exchange = await request("exchange", { ticket });
          if (stopped || !exchange.ok) return;
          // Cancel requests and clear the previous user's cached state as soon
          // as the session cookie changes, before retrieving the new profile.
          clearLogin();
          const profile = await fetch("/api/v1/auth/me", {
            credentials: "same-origin", cache: "no-store", signal: controller.signal,
          });
          if (stopped) return;
          if (!profile.ok) {
            stopped = true;
            window.location.replace("/login");
            return;
          }
          const me = (await profile.json()) as StoredUser;
          if (stopped) return;
          if (!Number.isInteger(me.id) || typeof me.username !== "string" || me.is_superuser) {
            stopped = true;
            window.location.replace("/login");
            return;
          }
          stopped = true;
          storeLogin("", {
            id: me.id, username: me.username, email: me.email, is_superuser: false,
          });
          window.location.replace("/");
          return;
        }
        // Renew only following real user interaction, no more than once every
        // 30 seconds. The server token also expires when the browser crashes.
        if (current && !current.is_superuser && lastActivity > lastRenewed &&
            Date.now() - lastRenewed >= 30_000) {
          const sentActivity = lastActivity;
          const renewal = await request("keepalive", {});
          if (renewal.ok) lastRenewed = sentActivity;
          else if (renewal.status === 401) {
            stopped = true;
            clearLogin();
            window.location.replace("/login");
          }
        }
      } catch {
        // Retry transient network failures, without overlapping requests.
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
  }, [api, boundary, logout]);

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
