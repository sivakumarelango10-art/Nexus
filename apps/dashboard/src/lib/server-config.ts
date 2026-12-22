import "server-only";
import { readFileSync } from "node:fs";
import { join } from "node:path";

/** Backend URL, read at request time (not baked into the bundle). */
export function backendUrl(): string {
  return (process.env.NEXUS_API_URL ?? "http://127.0.0.1:8765").replace(/\/$/, "");
}

/** API token for control actions: environment first, then the NEXUS root .env. */
export function apiToken(): string | undefined {
  return readSecret("NEXUS_API_TOKEN");
}

/** Optional distinct proxy token so the backend can cryptographically verify dashboard requests. */
export function proxyToken(): string | undefined {
  return readSecret("NEXUS_DASHBOARD_PROXY_TOKEN");
}

function readSecret(name: string): string | undefined {
  if (process.env[name]) return process.env[name];
  try {
    const text = readFileSync(join(process.cwd(), "..", "..", ".env"), "utf-8");
    const line = text.split(/\r?\n/).find((l) => l.startsWith(`${name}=`));
    const value = line?.slice(name.length + 1).trim();
    return value || undefined;
  } catch {
    return undefined;
  }
}
