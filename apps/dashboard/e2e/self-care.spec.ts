import { API, expect, ready, test } from "./fixtures";

/** Updating and repairing NEXUS itself. The E2E updater never installs anything. */
test("an update needs a second click and then shows its progress", async ({ page, request,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/updates");
  await ready(page);
  const version = page.locator("[data-panel='version']");
  await expect(version.getByText("A newer version is ready to install.")).toBeVisible();
  await version.getByText("What is new (2)").click();
  await expect(version.getByText("Explain why a scan was skipped")).toBeVisible();

  await version.getByRole("button", { name: "Install this version…" }).click();
  const confirm = version.getByRole("group", { name: "Confirm the update" });
  await expect(confirm).toContainText("goes back to the version you have now");
  await confirm.getByRole("button", { name: "Cancel" }).click();
  expect((await (await request.get(`${API}/api/self-care`)).json()).update.updates).toHaveLength(1);

  await version.getByRole("button", { name: "Install this version…" }).click();
  await confirm.getByRole("button", { name: /^Test and install/ }).click();
  await expect(version.getByRole("status").first()).toHaveText("Update #2 started.");
  const row = page.locator("[data-update='2']");
  await expect(row).toHaveAttribute("data-status", "preparing");
  await expect(version.getByRole("button", { name: /Install/ })).toHaveCount(0);

  // NEXUS restarts during the switch: the page keeps what it knew and says what is happening.
  await page.route("**/api/self-care", (route) => route.fulfill({ status: 503, body: "" }));
  test.info().annotations.push({ type: "note", description: "503 is expected here" });
  await expect(version.getByText(/NEXUS is restarting/)).toBeVisible();
  await expect(row).toBeVisible();
  await page.unroute("**/api/self-care");
  await expect(version.getByText(/NEXUS is restarting/)).toHaveCount(0);
});
test.use({ allowErrors: /503 \(Service Unavailable\)/ });

test("problems: safety code is off limits, a dismissal needs a reason", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/updates");
  await ready(page);
  const own = page.locator("[data-problem='2']");
  await expect(own).toContainText("NEXUS may not change this file itself");
  await expect(own.getByRole("button", { name: "Prepare a fix" })).toHaveCount(0);

  const other = page.locator("[data-problem='1']");
  // The test policy lets NEXUS only read its own repository, and the page says so up front.
  await expect(page.getByText(/Fixes can't be prepared right now/)).toBeVisible();
  await expect(other.getByRole("button", { name: "Prepare a fix" })).toBeDisabled();
  await other.getByRole("button", { name: "Dismiss" }).click();
  const save = other.getByRole("button", { name: "Dismiss until it happens again" });
  await expect(save).toBeDisabled();
  await other.getByLabel("Reason to dismiss").fill("the dashboard was off");
  await save.click();
  await expect(other).toHaveAttribute("data-state", "dismissed");
});
