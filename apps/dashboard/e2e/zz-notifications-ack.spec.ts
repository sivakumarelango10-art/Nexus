import { expect, ready, test } from "./fixtures";

// Runs last (files run in name order against one server): other tests need the unread alerts.

// 2026-12-12: "Acknowledge all" must clear every unread notification, and a refused request must
// say why instead of blaming the API.
test("acknowledge all clears the unread notifications", async ({ page }) => {
  await page.goto("/notifications");
  await ready(page);
  const unread = page.locator(".kpi").filter({ hasText: "Unread" }).locator(".kpi-value");
  await expect(unread).not.toHaveText("0");
  await page.getByRole("button", { name: "Acknowledge all" }).click();
  await expect(page.getByRole("status").filter({ hasText: "All notifications acknowledged." }))
    .toBeVisible();
  await expect(unread).toHaveText("0");
  await expect(page.getByRole("button", { name: "Acknowledge all" })).toBeDisabled();
});
