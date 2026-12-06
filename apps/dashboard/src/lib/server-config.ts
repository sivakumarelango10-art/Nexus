import "server-only";
import { readFileSync } from "node:fs";
import { join } from "node:path";

/** Backend URL, read at request time (not baked into the bundle). */
export function backendUrl(): string {
  return (process.env.NEXUS_API_URL ?? "http://127.0.0.1:8765").replace(/\/$/, "");
}

/** API token for control actions: environment first, then the NEXUS root .env. */
export function apiToken(): string | undefined {
  if (process.env.NEXUS_API_TOKEN) return process.env.NEXUS_API_TOKEN;
  try {
    const text = readFileSync(join(process.cwd(), "..", "..", ".env"), "utf-8");
    const line = text.split(/\r?\n/).find((l) => l.startsWith("NEXUS_API_TOKEN="));
    const value = line?.slice("NEXUS_API_TOKEN=".length).trim();
    return value || undefined;
  } catch {
    return undefined;
  }
}
