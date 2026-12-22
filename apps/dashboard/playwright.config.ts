import { defineConfig, devices } from "@playwright/test";

// Two runs at once (another worktree, or spec files split up) each need their own pair of ports.
const API_PORT = Number(process.env.NEXUS_E2E_API_PORT ?? 8799);
const WEB_PORT = Number(process.env.NEXUS_E2E_WEB_PORT ?? 3100);

export default defineConfig({
  testDir: "./e2e",
  timeout: 60_000,
  expect: { timeout: 10_000, toHaveScreenshot: { maxDiffPixelRatio: 0.002, threshold: 0.05, animations: "disabled" } },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: `http://127.0.0.1:${WEB_PORT}`,
    trace: "retain-on-failure",
    video: "retain-on-failure",
    viewport: { width: 1440, height: 900 },
  },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } },
      testIgnore: [/no-webgl\.spec/, /perf\.spec/, /soak\.spec/] },
    { name: "no-webgl", testMatch: /no-webgl\.spec/,
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 },
        launchOptions: { args: ["--disable-webgl", "--disable-webgl2", "--disable-3d-apis"] } } },
    { name: "perf", testMatch: /perf\.spec/,
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 },
        launchOptions: { args: ["--enable-gpu", "--ignore-gpu-blocklist", "--use-angle=d3d11",
          "--enable-unsafe-swiftshader=false", "--force_high_performance_gpu"] } } },
    { name: "soak", testMatch: /soak\.spec/,
      use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 }, video: "off",
        trace: "off",
        launchOptions: { args: ["--enable-gpu", "--ignore-gpu-blocklist", "--use-angle=d3d11",
          "--enable-unsafe-swiftshader=false", "--force_high_performance_gpu",
          "--js-flags=--expose-gc"] } } },
  ],
  webServer: [
    {
      command: `uv run python -m nexus.devtools.e2e_server --port ${API_PORT}`,
      cwd: "../..",
      url: `http://127.0.0.1:${API_PORT}/api/health`,
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      // its own build folder: `npm run e2e:build` first; a running dashboard keeps .next
      command: `npx next start --port ${WEB_PORT}`,
      url: `http://127.0.0.1:${WEB_PORT}`,
      env: { NEXUS_API_URL: `http://127.0.0.1:${API_PORT}`, NEXUS_API_TOKEN: "nexus-e2e-token",
        NEXT_DIST_DIR: ".next-e2e" },
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
