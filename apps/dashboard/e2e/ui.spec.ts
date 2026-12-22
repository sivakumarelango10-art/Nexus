import type { Locator, Page } from "@playwright/test";
import { API, expect, ready, test } from "./fixtures";

/** Regression tests for docs/UI_BUG_REGISTER.md (UI-002 to UI-010) and the 2026-12-22 audit. */

const TOKEN = { headers: { "X-Nexus-Token": "nexus-e2e-token" } };
const PHONE = { width: 390, height: 844 };

/** Texts cut off inside their own box, or by the box of the row or cell around them. */
const cut = (rows: Locator, parts: string) => rows.evaluateAll((els, sel) => els.flatMap((row) =>
  [...row.querySelectorAll<HTMLElement>(sel)].filter((el) => {
    const box = (el.closest("td") ?? row).getBoundingClientRect();
    const r = el.getBoundingClientRect();
    return r.width > 0 && (el.scrollWidth > el.clientWidth + 1 || r.right > box.right + 1
      || r.bottom > box.bottom + 1);
  }).map((el) => `${el.className}: ${el.textContent}`)), parts);

/** Serve the real API answer with some fields changed. */
async function patch(page: Page, url: string | RegExp, change: (data: never) => unknown) {
  await page.route(url, async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: change(await response.json() as never) });
  });
}

const bannerless = (page: Page) => page.locator("[data-panel='attention']");

test("overview: STOP and waiting approvals need attention, not only notifications", async ({
  page, request, consoleErrors }) => {
  void consoleErrors;
  await page.route("**/api/notifications?**", (route) => route.fulfill({ json: [] }));
  await page.goto("/");
  await ready(page);
  const panel = bannerless(page);
  await expect(panel).toContainText("waiting for your approval");
  await expect(panel).not.toContainText("Nothing needs your attention");
  try {
    expect((await request.post(`${API}/api/control/stop`, TOKEN)).status()).toBe(200);
    await expect(panel).toContainText("Emergency stop is on");
  } finally {
    expect((await request.post(`${API}/api/control/resume`, { ...TOKEN,
      data: { reason: "restore after the attention test", confirm: true } })).status()).toBe(200);
  }
  await expect(panel).not.toContainText("Emergency stop is on");
  await panel.getByRole("link", { name: /waiting for your approval/ }).click();
  await expect(page).toHaveURL(/\/autonomy$/);
});

test("overview: opening an alert keeps the page and the 3D stage alive", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/");
  await ready(page);
  await page.evaluate(() => { (window as unknown as { __same: boolean }).__same = true; });
  await bannerless(page).getByRole("link", { name: /critical issue/ }).click();
  await expect(page).toHaveURL(/\/notifications/);
  expect(await page.evaluate(() => (window as unknown as { __same?: boolean }).__same)).toBe(true);
});

test("overview: a health hint is readable, not cut off by its row", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.route("**/api/diagnostics", (route) => route.fulfill({ json: { status: "warn",
    checks: [{ name: "docker", status: "warn", summary: "Docker is not running",
      hint: "Start Docker Desktop, then run the scan again from the repositories page." }] } }));
  await page.goto("/");
  await ready(page);
  const rows = page.locator("[data-panel='health'] .row");
  await expect(rows.locator(".health-hint")).toBeVisible();
  expect(await cut(rows, ".row-main, .row-sub, .health-hint")).toEqual([]);
});

test("tasks: repair rows show status, repository, risk and model in full", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/tasks");
  await ready(page);
  const rows = page.locator("[data-panel='repair-jobs'] .row:not(.skeleton)");
  await expect(rows).toHaveCount(2);
  for (const width of [1440, 1280, 1024, 390]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await cut(rows, ".pill, .row-main, .row-sub"), `${width}px`).toEqual([]);
  }
});

test("phone: list rows show their text in full", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.setViewportSize({ width: 390, height: 844 });
  for (const [route, panel] of [["/", "attention"], ["/", "activity"], ["/", "health"],
    ["/tasks", "queue"], ["/integrations", "integration-platform"],
    ["/notifications", "cycles"]] as const) {
    await page.goto(route);
    await ready(page);
    const rows = page.locator(`[data-panel='${panel}'] .row:not(.skeleton)`);
    await expect(rows.first(), `${route} ${panel}`).toBeVisible();
    expect(await cut(rows, ".row-main, .row-sub"), `${route} ${panel}`).toEqual([]);
  }
});

test("tasks: a repair without risk reasons has no dangling dash", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await patch(page, "**/api/repairs", (rows: { risk_reasons: string[] }[]) =>
    rows.map((r) => ({ ...r, risk_reasons: [] })));
  await page.goto("/tasks");
  await ready(page);
  const detail = page.locator("[data-panel='repair-detail']");
  await expect(detail).toContainText("Risk: medium");
  expect(await detail.innerText()).not.toMatch(/Risk: \w+\s*[—:-]\s*$/m);
});

test("repositories: class labels fit their column", async ({ page, consoleErrors }) => {
  void consoleErrors;
  const classes = ["stable_production", "active_development", "experimental"];
  await patch(page, "**/api/repositories", (rows: object[]) => rows.map((r, i) =>
    ({ ...r, effective_class: classes[i % 3] })));
  await page.goto("/repositories");
  await ready(page);
  const rows = page.locator("[data-panel='repo-explorer'] tbody tr");
  await expect(rows).toHaveCount(6);
  for (const width of [1440, 1280, 1024]) {
    await page.setViewportSize({ width, height: 900 });
    expect(await cut(rows, ".pill"), `${width}px`).toEqual([]);
  }
});

test("phone: tables do not scroll sideways inside their panel", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.setViewportSize(PHONE);
  for (const [route, panels] of [["/repositories", ["repo-explorer"]],
    ["/autonomy", ["repo-policies"]],
    ["/integrations", ["integration-ai", "integration-notifications"]]] as const) {
    await page.goto(route);
    await ready(page);
    for (const id of panels) {
      const panel = page.locator(`[data-panel='${id}']`);
      await expect(panel.locator("tbody tr").first()).toBeVisible();
      const spill = await panel.locator(".scroll").evaluate((el) => el.scrollWidth - el.clientWidth);
      expect(spill, `${route} ${id}`).toBeLessThanOrEqual(0);
    }
  }
});

test("phone: every page can be reached from the menu without sideways scrolling", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.setViewportSize(PHONE);
  await page.goto("/");
  await ready(page);
  const nav = page.getByRole("navigation", { name: "Primary" });
  const menu = nav.getByRole("button", { name: /^Menu/ });
  await menu.click();
  const links = nav.getByRole("link");
  await expect(links).toHaveCount(12);
  for (const box of await links.evaluateAll((els) => els.map((el) => {
    const r = el.getBoundingClientRect();
    return { name: el.textContent, left: r.left, right: r.right, height: Math.round(r.height * 10) / 10 };
  }))) {
    expect(box.left, `${box.name} left edge`).toBeGreaterThanOrEqual(0);
    expect(box.right, `${box.name} right edge`).toBeLessThanOrEqual(PHONE.width);
    expect(box.height, `${box.name} touch height`).toBeGreaterThanOrEqual(44);
  }
  await page.keyboard.press("Escape");
  await expect(links.first()).toBeHidden();
  await expect(menu).toBeFocused();
  await menu.click();
  await nav.getByRole("link", { name: "Security & audit" }).click();
  await expect(page).toHaveURL(/\/security$/);
  await expect(links.first()).toBeHidden(); // choosing a page closes the menu
});

test("station list fits inside the stage", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/");
  await ready(page);
  const room = await page.evaluate(() => {
    const stage = document.querySelector(".stage")!.getBoundingClientRect();
    return [...document.querySelectorAll(".station-chip")].map((c) =>
      Math.round(stage.bottom - c.getBoundingClientRect().bottom));
  });
  expect(room).toHaveLength(6);
  expect(Math.min(...room)).toBeGreaterThanOrEqual(8);
});

test("security: an empty write scope says so", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await patch(page, "**/api/policy", (p: object) => ({ ...p, write_scope: [] }));
  await page.goto("/security");
  await ready(page);
  const value = page.locator("[data-panel='policy'] dt:text-is('Write scope') + dd");
  await expect(value).toHaveText(/^None/);
});

test("agents: message summaries and their opened payload are readable", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/agents");
  await ready(page);
  const panel = page.locator("[data-panel='agent-goal']");
  await page.locator("[data-goal-row='1'] button").click();
  await expect(panel.locator("[data-goal-id='1']")).toBeVisible();
  const first = panel.locator("li:has(details)").first();
  expect(await cut(panel.locator("li:has(details)"), "summary")).toEqual([]);
  await first.locator("summary").click();
  const pre = first.locator("pre");
  await expect(pre).toBeVisible();
  const [row, body] = await Promise.all([first.boundingBox(), pre.boundingBox()]);
  expect(body!.height).toBeGreaterThan(40);
  expect(body!.y + body!.height).toBeLessThanOrEqual(row!.y + row!.height + 1);
});

test.describe("failed requests are visible and say why", () => {
  test.use({ allowErrors: /Failed to load resource/ });
  const broken = (page: Page, url: string, status = 500, json: object = { detail: "database is locked" }) =>
    page.route(url, (route) => route.fulfill({ status, json }));

  test("integrations: a failed test shows its reason on screen", async ({ page, consoleErrors }) => {
    void consoleErrors;
    await broken(page, "**/control/integrations", 503, { detail: "GitHub sign-in has expired" });
    await page.goto("/integrations");
    await ready(page);
    const panel = page.locator("[data-panel='integration-github']");
    await panel.getByRole("button", { name: "Test connection" }).click();
    const text = panel.getByText(/GitHub sign-in has expired/);
    await expect(text).toBeVisible();
    const box = await text.boundingBox();
    expect(box!.width).toBeGreaterThan(100);
    expect(box!.height).toBeGreaterThan(10);
  });

  test("notifications: channels are unknown, not off, when the summary fails", async ({ page,
    consoleErrors }) => {
    void consoleErrors;
    await broken(page, "**/api/notifications/summary");
    await page.goto("/notifications");
    await ready(page);
    const panel = page.locator("[data-panel='channels']");
    await expect(panel).toContainText("Could not load");
    await expect(panel.getByText("off", { exact: true })).toHaveCount(0);
  });

  test("memory: statistics that fail do not load forever", async ({ page, consoleErrors }) => {
    void consoleErrors;
    await broken(page, "**/api/memory/stats");
    await page.goto("/memory");
    await ready(page);
    const panel = page.locator("[data-panel='memory-stats']");
    await expect(panel).toContainText("Could not load");
    await expect(panel.locator(".skeleton")).toHaveCount(0);
  });

  test("agents and memory: a repository list that fails is reported", async ({ page,
    consoleErrors }) => {
    void consoleErrors;
    await broken(page, "**/api/repositories");
    for (const [route, id] of [["/agents", "agent-start"], ["/memory", "memory-add"]]) {
      await page.goto(route!);
      await ready(page);
      await expect(page.locator(`[data-panel='${id}']`)).toContainText("Repositories did not load");
    }
  });

  test("triage: a refused dismissal keeps the form and the typed reason", async ({ page,
    consoleErrors }) => {
    void consoleErrors;
    await broken(page, "**/control/findings", 409, { detail: "a newer scan replaced this finding" });
    await page.goto("/repositories");
    await ready(page);
    const panel = page.locator("[data-panel='repo-health']");
    await page.getByRole("button", { name: "atlas-web" }).click();
    await panel.getByRole("button", { name: /^Dismiss finding F821/ }).click();
    await panel.getByLabel("Reason").fill("generated file, not ours");
    await panel.getByRole("button", { name: "Confirm" }).click();
    await expect(panel).toContainText("a newer scan replaced this finding");
    await expect(panel.getByLabel("Reason")).toHaveValue("generated file, not ours");
  });
});

test("autonomy: unsaved choices survive a change made elsewhere", async ({ page, request,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/autonomy");
  await ready(page);
  const form = page.locator("[data-panel='autonomy-global']");
  await form.getByLabel("Global: Merge").selectOption("deny");
  await form.getByLabel("Reason (kept in the audit log)").fill("half-typed reason");
  const before = (await (await request.get(`${API}/api/autonomy`)).json()).global as {
    mode: number; default_mode: number };
  const set = (default_mode: number) => request.post(`${API}/api/autonomy/global`, { ...TOKEN,
    data: { default_mode, reason: "changed in another window" } });
  try {
    expect((await set(before.default_mode === 1 ? 2 : 1)).status()).toBe(200);
    // any live change makes the page read the settings again
    expect((await request.post(`${API}/api/control/stop`, TOKEN)).status()).toBe(200);
    await expect(form.getByLabel("Default for repositories"))
      .toHaveValue(String(before.default_mode === 1 ? 2 : 1)); // untouched fields follow the API
    await expect(form.getByLabel("Global: Merge")).toHaveValue("deny");
    await expect(form.getByLabel("Reason (kept in the audit log)")).toHaveValue("half-typed reason");
  } finally {
    expect((await request.post(`${API}/api/control/resume`, { ...TOKEN,
      data: { reason: "restore after the unsaved-form test", confirm: true } })).status()).toBe(200);
    expect((await set(before.default_mode)).status()).toBe(200);
  }
});

test("autonomy: the repository filter ignores upper and lower case", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await patch(page, "**/api/autonomy", (d: { repositories: { full_name: string }[] }) => ({ ...d,
    repositories: d.repositories.map((r) => ({ ...r,
      full_name: r.full_name.replace("atlas-web", "Atlas-Web") })) }));
  await page.goto("/autonomy");
  await ready(page);
  await page.getByLabel("Filter repository policies").fill("atlas");
  await expect(page.locator("[data-panel='repo-policies'] tbody tr")).toHaveCount(1);
});

test("a selected repository, repair and goal are in the address and survive a reload", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/repositories");
  await ready(page);
  await page.getByRole("button", { name: "orbit-api" }).click();
  await expect(page).toHaveURL(/repo=nexus-e2e(%2F|\/)orbit-api/);
  await page.reload();
  await expect(page.locator("[data-panel='repo-health'] h2")).toHaveText(/orbit-api/);
  await page.goto("/tasks?repair=1");
  await expect(page.locator("[data-panel='repair-detail'] h2")).toContainText("#1");
  await page.goto("/agents?goal=1");
  await expect(page.locator("[data-panel='agent-goal'] h2")).toHaveText("Goal #1");
});

test("memory: clearing the search shows everything again", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/memory");
  await ready(page);
  const entries = page.locator(".memory-entry");
  await expect(entries).toHaveCount(5);
  const search = page.getByLabel("Search memory");
  const asked = page.waitForRequest(/\/api\/memory\?.*q=prisma/);
  await search.fill("prisma");
  await search.press("Enter");
  await asked;
  const all = page.waitForRequest((r) => /\/api\/memory\?/.test(r.url()) && !r.url().includes("q="),
    { timeout: 4000 });
  await search.fill("");
  await all;
  await expect(entries).toHaveCount(5);
});

test("repositories: a category on the overview opens the filtered list, and columns sort", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/");
  await ready(page);
  await page.locator("[data-panel='categories'] a", { hasText: "backend system" }).click();
  await expect(page).toHaveURL(/\/repositories\?q=backend/);
  const names = page.locator("[data-panel='repo-explorer'] tbody .link-btn");
  await expect(names).toHaveText(["ledger-cli", "nexus-sandbox-fixture", "orbit-api"]);
  await expect(page.getByLabel("Filter repositories")).toHaveValue("backend system");
  const issues = page.getByRole("columnheader", { name: "Issues" });
  await issues.getByRole("button").click(); // most first
  await expect(names).toHaveText(["ledger-cli", "nexus-sandbox-fixture", "orbit-api"]);
  await expect(issues).toHaveAttribute("aria-sort", "descending");
  await issues.getByRole("button").click();
  await expect(names).toHaveText(["orbit-api", "nexus-sandbox-fixture", "ledger-cli"]);
  await expect(issues).toHaveAttribute("aria-sort", "ascending");
});

test("autonomy: a repository's fix limits and note are saved and shown again", async ({ page,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/autonomy?repo=nexus-e2e/hydra-3d");
  await ready(page);
  const editor = page.locator("[data-panel='policy-editor']");
  const save = editor.getByRole("button", { name: "Save" });
  await editor.getByLabel("Files per fix").fill("50");
  await editor.getByLabel("Reason (kept in the audit log)").fill("small fixes only here");
  await expect(editor.getByRole("alert")).toContainText("files per fix 0 to 10");
  await expect(save).toBeDisabled();
  await editor.getByLabel("Files per fix").fill("2");
  await editor.getByLabel("Note to yourself").fill("fragile shaders");
  await save.click();
  await expect(page.locator("[data-autonomy-message]")).toContainText("Saved the policy");
  await expect(editor.locator(".unsaved")).toHaveCount(0);
  await page.reload();
  await expect(editor.getByLabel("Files per fix")).toHaveValue("2");
  await expect(editor.getByLabel("Note to yourself")).toHaveValue("fragile shaders");
  await expect(editor.getByLabel("Lines per fix")).toHaveValue("");
});
