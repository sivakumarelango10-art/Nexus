"use client";

import { useEffect, useState } from "react";
import { getJson } from "./api";

export type ApiResult<T> =
  | { status: "loading"; data: null; error: null }
  | { status: "ok"; data: T; error: null }
  | { status: "error"; data: null; error: string };

/** Fetch JSON from the NEXUS API; aborted on unmount/argument change. `refreshKey` refetches. */
export function useApi<T>(path: string | null, refreshKey: unknown = 0): ApiResult<T> {
  const [result, setResult] = useState<{ key: string | null; value: ApiResult<T> }>({
    key: null, value: { status: "loading", data: null, error: null } });
  const key = path === null ? null : `${path}#${String(refreshKey)}`;

  useEffect(() => {
    if (path === null) return;
    const controller = new AbortController();
    getJson<T>(path, controller.signal)
      .then((data) => setResult({ key, value: { status: "ok", data, error: null } }))
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setResult({ key, value: { status: "error", data: null,
          error: err instanceof Error ? err.message : "request failed" } });
      });
    return () => controller.abort();
  }, [path, key]);

  if (path === null) return { status: "loading", data: null, error: null };
  if (result.key !== key) {
    // A refresh of the same path keeps showing the last good data (no skeleton flash, no
    // shift); a different path starts from loading.
    const samePath = result.key !== null && result.key.slice(0, result.key.lastIndexOf("#")) === path;
    return samePath && result.value.status === "ok" ? result.value
      : { status: "loading", data: null, error: null };
  }
  return result.value;
}
