import { expect, ready, test } from "./fixtures";

/** Gate 7 (hardware): p95 frame time of the 3D command center. Run on the target GPU:
 *  npm run e2e:perf. Skips itself when only a software renderer is available. */
test("gate 7: p95 frame time within budget", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/");
  await ready(page);
  const mode = await page.locator(".stage").getAttribute("data-mode");
  test.skip(mode !== "3d", "no hardware WebGL in this browser session");
  await page.waitForTimeout(4000); // quality tier settles
  const frames: number[] = await page.evaluate(() => new Promise((resolve) => {
    const out: number[] = [];
    let last = performance.now();
    const end = last + 8000;
    const tick = (t: number) => {
      out.push(t - last);
      last = t;
      if (t < end) requestAnimationFrame(tick); else resolve(out);
    };
    requestAnimationFrame(tick);
  }));
  const sorted = [...frames].sort((a, b) => a - b);
  const p95 = sorted[Math.floor(sorted.length * 0.95)] ?? 999;
  const tier = await page.locator("[data-tier]").first().getAttribute("data-tier");
  await page.screenshot({ path: "test-results/command-center-3d.png" });
  await page.goto("/tasks");
  await page.waitForTimeout(2500); // camera flight to the repair forge
  await page.screenshot({ path: "test-results/command-center-3d-tasks.png" });
  console.log(`p95 frame time ${p95.toFixed(2)} ms at tier ${tier}`);
  expect(p95).toBeLessThanOrEqual(tier === "low" ? 33.4 : 16.7 * 1.1);
});
