import { expect, ready, test } from "./fixtures";

/** UI-19 (hardware): no memory or GPU-resource growth over a long session. Cycles through the
 *  six station views (client-side navigation, so the 3D canvas lives the whole time) and
 *  compares the JS heap after garbage collection, live geometries, textures, shader programs
 *  and DOM nodes before and after. Run: npm run e2e:soak (NEXUS_SOAK_MINUTES, default 10). */
const MINUTES = Number(process.env.NEXUS_SOAK_MINUTES ?? 10);
const VIEWS = ["/", "/repositories", "/tasks", "/autonomy", "/projects", "/security"];

test("long session: no memory or GPU resource growth", async ({ page, consoleErrors }) => {
  void consoleErrors;
  test.setTimeout((MINUTES + 4) * 60_000);
  await page.goto("/");
  await ready(page);
  test.skip(await page.locator(".stage").getAttribute("data-mode") !== "3d",
    "no hardware WebGL in this browser session");
  await page.waitForTimeout(15_000); // quality tier settles; its shaders compile once

  const lap = async () => {
    for (const route of VIEWS) {
      await page.locator(`.sidebar a[href="${route}"]`).click();
      await page.waitForURL(`**${route}`);
      await page.waitForTimeout(2500); // camera flight and data load
    }
  };
  const sample = () => page.evaluate(async () => {
    (window as unknown as { gc?: () => void }).gc?.();
    await new Promise((r) => setTimeout(r, 300));
    const c = document.querySelector("canvas") as HTMLCanvasElement;
    const heap = (performance as unknown as { memory?: { usedJSHeapSize: number } }).memory;
    return { heapMb: Math.round((heap?.usedJSHeapSize ?? 0) / 1e5) / 10,
      geometries: Number(c.dataset.geometries), textures: Number(c.dataset.textures),
      programs: Number(c.dataset.programs), nodes: document.getElementsByTagName("*").length };
  });

  await lap(); // warm-up: every view, lazy chunk and shader is loaded once
  const first = await sample();
  const end = Date.now() + MINUTES * 60_000;
  let laps = 0;
  while (Date.now() < end) {
    await lap();
    laps += 1;
    if (laps % 8 === 0) console.log(`lap ${laps}: ${JSON.stringify(await sample())}`);
  }
  const last = await sample();
  console.log(`soak ${MINUTES} min, ${laps} laps (${laps * VIEWS.length} station visits)`);
  console.log(`first ${JSON.stringify(first)}`);
  console.log(`last  ${JSON.stringify(last)}`);
  expect(laps).toBeGreaterThan(0);
  expect(last.geometries).toBeLessThanOrEqual(first.geometries + 5);
  expect(last.textures).toBeLessThanOrEqual(first.textures + 2);
  expect(last.programs).toBeLessThanOrEqual(first.programs + 2);
  expect(last.nodes).toBeLessThanOrEqual(first.nodes * 1.1 + 200);
  expect(last.heapMb).toBeLessThanOrEqual(first.heapMb * 1.25 + 5);
});
