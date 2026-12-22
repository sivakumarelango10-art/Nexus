import { test as base, expect, type Page } from "@playwright/test";

export const API = `http://127.0.0.1:${process.env.NEXUS_E2E_API_PORT ?? 8799}`;
export const ROUTES = ["/", "/repositories", "/tasks", "/agents", "/chat", "/memory", "/autonomy", "/projects", "/integrations",
  "/updates",  "/security", "/notifications"];

/** Gate 1: every console error / uncaught exception fails the test (unless explicitly allowed). */
export const test = base.extend<{ consoleErrors: string[]; allowErrors: RegExp | null }>({
  allowErrors: [null, { option: true }],
  consoleErrors: async ({ page, allowErrors }, use) => {
    const errors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error" && !allowErrors?.test(msg.text())) {
        errors.push(`console.error: ${msg.text()}`);
      }
    });
    page.on("pageerror", (err) => {
      if (!allowErrors?.test(err.message)) errors.push(`pageerror: ${err.message}`);
    });
    await use(errors);
    expect(errors, "console errors / unhandled exceptions").toEqual([]);
  },
});
export { expect };

export async function ready(page: Page) {
  await expect(page.locator("[data-connection='live']")).toBeVisible();
  await expect(page.locator(".stage")).not.toHaveAttribute("data-mode", "probe");
  await page.evaluate(() => document.fonts.ready);
}

/** Records layout shifts not caused by input (CLS). Must run before navigation. */
export async function trackCls(page: Page) {
  await page.addInitScript(() => {
    const w = window as unknown as { __cls: number };
    w.__cls = 0;
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries() as (PerformanceEntry & { value: number;
        hadRecentInput: boolean })[]) {
        if (!entry.hadRecentInput) w.__cls += entry.value;
      }
    }).observe({ type: "layout-shift", buffered: true });
  });
}
