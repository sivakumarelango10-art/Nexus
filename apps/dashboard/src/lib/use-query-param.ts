"use client";

import { useCallback, useSyncExternalStore } from "react";

const CHANGED = "nexus:query";

function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener);
  window.addEventListener(CHANGED, listener);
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

/** The same for a numeric id; anything that is not a positive whole number counts as absent. */
export function useQueryId(name: string): [number | null, (value: number | null) => void] {
  const [raw, setRaw] = useQueryParam(name);
  const id = raw !== null && /^[1-9]\d{0,14}$/.test(raw) ? Number(raw) : null;
  const set = useCallback((next: number | null) => setRaw(next === null ? null : String(next)),
    [setRaw]);
  return [id, set];
}
