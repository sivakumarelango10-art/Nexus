"use client";

import { useCallback, useSyncExternalStore } from "react";

const CHANGED = "nexus:query";

/** Next changes the address with `history.pushState`, which fires no event: following a menu link
 *  to the page you are on dropped `?q=` while the filter stayed. Announce it, once per page. */
let watching = false;
function watchPushState() {
  if (watching) return;
  watching = true;
  const push = window.history.pushState;
  window.history.pushState = function pushState(...args: Parameters<History["pushState"]>) {
    push.apply(window.history, args);
    // after React has finished with the navigation that is calling us
    queueMicrotask(() => window.dispatchEvent(new Event(CHANGED)));
  };
}

function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener);
  window.addEventListener(CHANGED, listener);
  watchPushState();
  return () => {
    window.removeEventListener("popstate", listener);
    window.removeEventListener(CHANGED, listener);
  };
}

/** A selection kept in the address (`?repo=…`), so a reload or a shared link opens the same
 *  thing. Null on the server and during hydration. */
export function useQueryParam(name: string): [string | null, (value: string | null) => void] {
  const value = useSyncExternalStore(subscribe,
    () => new URLSearchParams(window.location.search).get(name), () => null);
  const set = useCallback((next: string | null) => {
    const url = new URL(window.location.href);
    if (next) url.searchParams.set(name, next);
    else url.searchParams.delete(name);
    window.history.replaceState(window.history.state, "", url);
    window.dispatchEvent(new Event(CHANGED));
  }, [name]);
  return [value, set];
}

/** The same for a repository; anything that is not `owner/name` counts as absent, because the
 *  value becomes part of an API path. */
export function useQueryRepo(name: string): [string | null, (value: string | null) => void] {
  const [raw, setRaw] = useQueryParam(name);
  return [raw !== null && isRepoName(raw) ? raw : null, setRaw];
}

export function isRepoName(value: string): boolean {
  return /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/.test(value)
    && !value.split("/").some((part) => part === "." || part === "..");
}

/** The same for a numeric id; anything that is not a positive whole number counts as absent. */
export function useQueryId(name: string): [number | null, (value: number | null) => void] {
  const [raw, setRaw] = useQueryParam(name);
  const id = raw !== null && /^[1-9]\d{0,14}$/.test(raw) ? Number(raw) : null;
  const set = useCallback((next: number | null) => setRaw(next === null ? null : String(next)),
    [setRaw]);
  return [id, set];
}
