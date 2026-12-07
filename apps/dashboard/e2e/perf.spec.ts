import { expect, ready, test } from "./fixtures";

/** Gate 7 (hardware): p95 frame time of the 3D command center. Run on the target GPU:
 *  npm run e2e:perf. Skips itself when only a software renderer is available. */
test("gate 7: p95 frame time within budget", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/");
  await ready(page);
  const mode = await page.locator(".stage").getAttribute("data-mode");
  test.skip(mode !== "3d", "no hardware WebGL in this browser session");
  await page.waitForTimeout(20_000); // the quality tier may step up after 10 s holding budget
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
  const canvas = page.locator("canvas").first();
  const calls = Number(await canvas.getAttribute("data-calls"));
  const triangles = Number(await canvas.getAttribute("data-triangles"));
  const gpu = await page.evaluate(() => {
    const gl = document.createElement("canvas").getContext("webgl2");
    const ext = gl?.getExtension("WEBGL_debug_renderer_info");
    return gl && ext ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL)) : "unknown";
  });
  console.log(`GPU ${gpu}; ${frames.length} frames; draw calls ${calls}; triangles ${triangles}`);
  const budgets = { high: { calls: 150, triangles: 600_000 },
    medium: { calls: 100, triangles: 300_000 }, low: { calls: 60, triangles: 120_000 } };
  const budget = budgets[(tier ?? "medium") as keyof typeof budgets];
  expect(calls).toBeGreaterThan(0);
  expect(calls).toBeLessThanOrEqual(budget.calls);
  expect(triangles).toBeLessThanOrEqual(budget.triangles);
  await page.screenshot({ path: "test-results/command-center-3d.png" });
  await page.goto("/tasks");
  await page.waitForTimeout(2500); // camera flight to the repair forge
  await page.screenshot({ path: "test-results/command-center-3d-tasks.png" });
  const p99 = sorted[Math.floor(sorted.length * 0.99)] ?? 999;
  const long = frames.filter((f) => f > 33.4).length;
  console.log(`p95 frame time ${p95.toFixed(2)} ms at tier ${tier}; p99 ${p99.toFixed(2)} ms; max ${
    Math.max(...frames).toFixed(1)} ms; ${long} frames over 33.4 ms`);
  expect(p95).toBeLessThanOrEqual(tier === "low" ? 33.4 : 16.7 * 1.1);
});
