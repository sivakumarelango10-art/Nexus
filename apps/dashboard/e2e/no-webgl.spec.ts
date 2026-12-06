import { expect, ready, ROUTES, test } from "./fixtures";

test("gate 5: dashboard works fully in 2D without WebGL", async ({ page, consoleErrors }) => {
  void consoleErrors;
  for (const route of ROUTES) {
    await page.goto(`${route}?gl=force`); // even when 3D is requested
    await ready(page);
    await expect(page.locator(".stage")).toHaveAttribute("data-mode", "2d");
    await expect(page.locator("[data-fallback='2d']")).toBeVisible();
    await expect(page.locator("main h2").first()).toBeVisible();
  }
});
