// Builds the dashboard for the Playwright suite into .next-e2e, so a dashboard that is running
// from .next (scripts/windows/start_nexus.ps1) keeps serving its own build untouched.
import { spawnSync } from "node:child_process";

const result = spawnSync("npx", ["next", "build"], {
  stdio: "inherit",
  shell: process.platform === "win32",
  env: { ...process.env, NEXT_DIST_DIR: ".next-e2e" },
});
process.exit(result.status ?? 1);
