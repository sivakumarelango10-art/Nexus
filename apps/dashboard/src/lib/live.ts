"use client";

import { useSyncExternalStore } from "react";
import { API_BASE } from "./api";
import type { NexusState } from "./types";

export type Connection = "connecting" | "live" | "stale" | "offline";

export interface LiveSnapshot {
  state: NexusState | null;
  connection: Connection;
  /** When the data last changed. */
  receivedAt: number | null;
}

/** Reconnect delays: 1 s, 2 s, 4 s … capped at 30 s. */
export function backoff(attempt: number): number {
  return Math.min(30_000, 1000 * 2 ** Math.max(0, attempt));
}

/** The API sends data or a ping at least every 10 seconds. After this much silence the page says
 *  "stale", even if the connection still claims to be open. */
export const STALE_AFTER_MS = 25_000;

type Listener = () => void;

export class LiveStore {
  private snapshot: LiveSnapshot = { state: null, connection: "connecting", receivedAt: null };
  private listeners = new Set<Listener>();
  private source: EventSource | null = null;
  private attempt = 0;
  private heardAt = 0;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private staleTimer: ReturnType<typeof setInterval> | null = null;

  subscribe = (listener: Listener) => {
    this.listeners.add(listener);
    if (this.listeners.size === 1) this.open();
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0) this.close();
    };
  };

  getSnapshot = () => this.snapshot;

  getServerSnapshot = () => SERVER_SNAPSHOT;

  private set(next: Partial<LiveSnapshot>) {
    this.snapshot = { ...this.snapshot, ...next };
    this.listeners.forEach((l) => l());
  }

  private open() {
    if (typeof window === "undefined" || this.source) return;
    const source = new EventSource(`${API_BASE}/api/events`);
    this.source = source;
    source.addEventListener("state", (event) => {
      try {
        const state = JSON.parse((event as MessageEvent<string>).data) as NexusState;
        this.attempt = 0;
        this.heardAt = Date.now();
        this.set({ state, connection: "live", receivedAt: this.heardAt });
      } catch {
        // malformed frame: keep the last good state, it will be marked stale by the timer
      }
    });
    source.addEventListener("ping", () => {
      this.heardAt = Date.now();
      if (this.snapshot.state && this.snapshot.connection !== "live") this.set({ connection: "live" });
    });
    source.onerror = () => {
      source.close();
      this.source = null;
      this.set({ connection: this.snapshot.state ? "stale" : "offline" });
      this.retryTimer = setTimeout(() => this.open(), backoff(this.attempt++));
    };
    if (!this.staleTimer) {
      this.staleTimer = setInterval(() => {
        if (this.snapshot.connection === "live" && Date.now() - this.heardAt > STALE_AFTER_MS) {
          this.set({ connection: "stale" });
        }
      }, 5000);
    }
  }

  private close() {
    this.source?.close();
    this.source = null;
    if (this.retryTimer) clearTimeout(this.retryTimer);
    if (this.staleTimer) clearInterval(this.staleTimer);
    this.retryTimer = null;
    this.staleTimer = null;
  }
}

const SERVER_SNAPSHOT: LiveSnapshot = { state: null, connection: "connecting", receivedAt: null };
const store = new LiveStore();

export function useLive(): LiveSnapshot {
  return useSyncExternalStore(store.subscribe, store.getSnapshot, store.getServerSnapshot);
}
