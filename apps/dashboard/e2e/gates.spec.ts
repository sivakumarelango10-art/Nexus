import AxeBuilder from "@axe-core/playwright";
import { API, expect, ready, ROUTES, test, trackCls } from "./fixtures";

test.describe("gate 1 + 2: no errors, no layout shift, no overflow", () => {
  for (const route of ROUTES) {
    test(`route ${route}`, async ({ page, consoleErrors }) => {
      void consoleErrors;
      await trackCls(page);
      await page.goto(route);
      await ready(page);
      await page.waitForTimeout(3000); // live SSE updates + data fetches settle
      const cls = await page.evaluate(() => (window as unknown as { __cls: number }).__cls);
      expect(cls).toBe(0);
    });
  }

  for (const size of [{ width: 1280, height: 720 }, { width: 1440, height: 900 },
    { width: 1920, height: 1080 }, { width: 1024, height: 768 }, { width: 768, height: 1024 },
    { width: 390, height: 844 }]) {
    test(`no horizontal overflow at ${size.width}x${size.height}`, async ({ page, consoleErrors }) => {
      void consoleErrors;
      await page.setViewportSize(size);
      for (const route of ROUTES) {
        await page.goto(route);
        await ready(page);
        const overflow = await page.evaluate(() =>
          document.documentElement.scrollWidth - document.documentElement.clientWidth);
        expect(overflow, route).toBeLessThanOrEqual(0);
      }
    });
  }
});

test.describe("gate 3: visual regression (3D canvas and timestamps masked)", () => {
  for (const route of ROUTES) {
    test(`visual ${route}`, async ({ page, consoleErrors }) => {
      void consoleErrors;
      await page.goto(route);
      await ready(page);
      await page.waitForTimeout(1500);
      const name = route === "/" ? "overview" : route.slice(1);
      await expect(page).toHaveScreenshot(`${name}.png`, {
        fullPage: true,
        mask: [page.locator(".stage"), page.locator(".ts"), page.locator(".conn"),
          page.locator("[data-mask]")],
      });
    });
  }
});

test("gate 4: WebGL context loss falls back to 2D and recovers", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/?gl=force");
  await ready(page);
  const stage = page.locator(".stage");
  await expect(stage).toHaveAttribute("data-mode", "3d");
  await expect(page.locator("canvas")).toBeVisible();
  await page.waitForTimeout(1500);
  await page.evaluate(() => {
    const canvas = document.querySelector("canvas") as HTMLCanvasElement;
    const gl = (canvas.getContext("webgl2") ?? canvas.getContext("webgl")) as WebGLRenderingContext;
    const ext = gl.getExtension("WEBGL_lose_context");
    (window as unknown as { __lose: unknown }).__lose = ext;
    ext?.loseContext();
  });
  await expect(stage).toHaveAttribute("data-mode", "2d");
  await expect(stage).toHaveAttribute("data-gl", "lost");
  await expect(page.locator("[data-fallback='2d']")).toBeVisible();
  await page.evaluate(() => (window as unknown as { __lose: { restoreContext(): void } })
    .__lose.restoreContext());
  await expect(stage).toHaveAttribute("data-mode", "3d");
  await page.waitForTimeout(1500); // scene renders again without errors
});

test("gate 6: reduced motion — no animation longer than 150 ms", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const route of ["/", "/tasks", "/repositories"]) {
    await page.goto(route);
    await ready(page);
    await expect(page.locator(".stage")).toHaveAttribute("data-reduced-motion", "true");
    const longest = await page.evaluate(() => Math.max(0, ...document.getAnimations().map((a) => {
      const timing = a.effect?.getComputedTiming();
      return Number(timing?.duration ?? 0) * Number(timing?.iterations === Infinity ? 1 :
        timing?.iterations ?? 1);
    })));
    expect(longest, route).toBeLessThanOrEqual(150);
  }
});

test("gate 8: accessibility — zero serious/critical axe violations", async ({ page, consoleErrors }) => {
  void consoleErrors;
  for (const route of ROUTES) {
    await page.goto(route);
    await ready(page);
    await page.waitForTimeout(800);
    const results = await new AxeBuilder({ page }).exclude("canvas").analyze();
    const serious = results.violations.filter((v) => v.impact === "serious" || v.impact === "critical")
      .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).slice(0, 3).join(", ")}`);
    expect(serious, route).toEqual([]);
  }
});

test.describe("gate 9: a failing panel does not take down the dashboard", () => {
  test.use({ allowErrors: /injected fault in activity|The above error occurred/ });
  test("activity panel fault", async ({ page, consoleErrors }) => {
    void consoleErrors;
    await page.addInitScript(() => window.localStorage.setItem("nexus:fault", "activity"));
    await page.goto("/");
    await ready(page);
    await expect(page.locator("[data-fallback='Activity']")).toBeVisible();
    await expect(page.locator("[data-panel='repairs'] .rows")).toBeVisible();
    await page.getByRole("navigation", { name: "Primary" })
      .getByRole("link", { name: "Repositories" }).click();
    await expect(page.locator("table")).toBeVisible();
  });
});

test("gate 10: avatar state equals the backend's real job state", async ({ page, request,
  consoleErrors }) => {
  void consoleErrors;
  const state = await (await request.get(`${API}/api/state`)).json();
  expect(state.agent.state).toBe("scanning"); // seeded running scan job
  await page.goto("/?gl=force");
  await ready(page);
  await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state",
    state.agent.state);
  await expect(page.locator(".stage-caption-agent")).toHaveText("agent at Scanner");
});

test("platform health shows the backend's real diagnostics", async ({ page, request,
  consoleErrors }) => {
  void consoleErrors;
  const report = await (await request.get(`${API}/api/diagnostics`)).json() as {
    checks: { name: string; status: string; summary: string }[] };
  const problems = report.checks.filter((c) => c.status !== "ok");
  await page.goto("/");
  await ready(page);
  const panel = page.getByRole("list", { name: "Platform health checks" });
  await expect(panel).toBeVisible();
  for (const c of problems) {  // every non-ok check is listed with its own status and summary
    const row = panel.locator(".row").filter({
      has: page.locator(".row-main", { hasText: new RegExp(`^${c.name}$`) }) });
    await expect(row.locator(".pill")).toHaveText(c.status);
    await expect(row).toContainText(c.summary.slice(0, 40));
  }
  if (!problems.length) await expect(panel).toContainText(`All ${report.checks.length} checks passed.`);
});

test("live scene follows a backend event it did not cause (SSE push, no reload)", async ({
  page, request, consoleErrors }) => {
  void consoleErrors;
  const token = { headers: { "X-Nexus-Token": "nexus-e2e-token" } };
  await page.goto("/?gl=force");
  await ready(page);
  const agent = page.locator("[data-agent-state]");
  await expect(agent).toHaveAttribute("data-agent-state", "scanning");
  let navigations = 0;
  page.on("framenavigated", () => { navigations += 1; });
  try {
    expect((await request.post(`${API}/api/control/stop`, token)).status()).toBe(200);
    await expect(agent).toHaveAttribute("data-agent-state", "stopped");
    await expect(page.locator(".stage-caption-agent")).toHaveText("agent at Audit vault");
  } finally {
    expect((await request.post(`${API}/api/control/resume`, {
      ...token,
      data: { reason: "restore after SSE push test", confirm: true },
    })).status()).toBe(200);
  }
  await expect(agent).toHaveAttribute("data-agent-state", "scanning");
  await expect(page.locator(".stage-caption-agent")).toHaveText("agent at Scanner");
  expect(navigations).toBe(0);
});

test("emergency stop round-trip through the dashboard", async ({ page, request, consoleErrors }) => {
  void consoleErrors;
  let resumeCalls = 0;
  const resumeBodies: unknown[] = [];
  page.on("request", (req) => {
    if (req.method() === "POST" && req.url().endsWith("/control/resume")) {
      resumeCalls += 1;
      try { resumeBodies.push(req.postDataJSON()); } catch { resumeBodies.push(null); }
    }
  });
  await page.goto("/security");
  await ready(page);
  await page.getByRole("button", { name: "Emergency stop" }).click();
  await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state", "stopped");
  await expect(page.locator(".stage-caption-agent")).toHaveText("agent at Audit vault");

  await page.getByRole("button", { name: "Resume agent" }).click();
  const dialog = page.getByRole("dialog", { name: "Confirm Resume Agent" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("STOP active");
  const confirmBtn = dialog.getByRole("button", { name: "Confirm resume" });
  const reasonBox = dialog.getByLabel("Reason (required, recorded in the audit log)");
  await expect(confirmBtn).toBeDisabled();
  await reasonBox.fill("   ");
  await expect(confirmBtn).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  expect(resumeCalls).toBe(0);
  await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state", "stopped");

  await page.getByRole("button", { name: "Resume agent" }).click();
  await expect(dialog).toBeVisible();
  await reasonBox.fill("end-to-end confirmed resume test");
  await confirmBtn.click();
  await expect(dialog).toBeHidden();
  expect(resumeCalls).toBe(1);
  expect(resumeBodies[0]).toEqual({
    reason: "end-to-end confirmed resume test",
    confirm: true,
  });
  expect((await (await request.get(`${API}/api/policy`)).json()).stop).toBe(false);
  await expect(page.locator(".control-banner[data-tone='success']")).toBeVisible();
  await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state", "scanning");
});

test.describe("resume error handling", () => {
  test.use({ allowErrors: /500 \(Internal Server Error\)/ });

  test("resume confirmation shows visible error when backend rejects resume", async ({
    page, request, consoleErrors }) => {
    void consoleErrors;
    await page.goto("/security");
    await ready(page);
    await page.getByRole("button", { name: "Emergency stop" }).click();
    await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state", "stopped");

    try {
      await page.route("**/control/resume", async (route) => {
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ error: "simulated resume failure" }),
        });
      });
      await page.getByRole("button", { name: "Resume agent" }).click();
      const dialog = page.getByRole("dialog", { name: "Confirm Resume Agent" });
      await expect(dialog).toBeVisible();
      await dialog.getByLabel("Reason (required, recorded in the audit log)")
        .fill("attempt that backend rejects");
      await dialog.getByRole("button", { name: "Confirm resume" }).click();
      await expect(dialog.getByRole("alert")).toContainText("simulated resume failure");
      await expect(dialog.getByRole("alert")).toContainText("STOP remains active");
      await expect(dialog).toBeVisible();
      await expect(page.locator(".control-banner[data-tone='success']")).toHaveCount(0);
      await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state", "stopped");
    } finally {
      await page.unroute("**/control/resume");
      expect((await request.post(`${API}/api/control/resume`, {
        headers: { "X-Nexus-Token": "nexus-e2e-token" },
        data: { reason: "restore after resume error test", confirm: true },
      })).status()).toBe(200);
    }
  });
});

test("notification centre: unread badge, delivery status and acknowledge round-trip", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/notifications");
  await ready(page);
  const badge = page.locator(".nav-link[href='/notifications'] .nav-badge");
  await expect(badge).toHaveText("3"); // seeded: CRITICAL, ERROR, WARNING unread
  await expect(badge).toHaveAttribute("data-severity", "CRITICAL");
  const list = page.locator("[data-panel='notifications']");
  await expect(list.locator(".notif").first()).toContainText("1 critical issue(s) in atlas-web");
  await expect(list.getByText("desktop sent", { exact: true })).toBeVisible();
  await expect(list.getByText("desktop failed", { exact: true })).toBeVisible();
  await expect(list.getByText("desktop pending", { exact: true })).toBeVisible();
  await expect(list.getByText("×4")).toBeVisible();
  await expect(list.getByText("job #6")).toBeVisible();
  for (const width of [1440, 1024, 768]) { // the row's action column never spills sideways
    await page.setViewportSize({ width, height: 900 });
    const spill = await list.locator(".scroll").evaluate((el) => el.scrollWidth - el.clientWidth);
    expect(spill, `notification list overflow at ${width}px`).toBeLessThanOrEqual(0);
  }
  await page.setViewportSize({ width: 1440, height: 900 });

  await page.getByRole("button", { name: "Send test alert" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Test notification sent." }))
    .toBeVisible();
  await expect(badge).toHaveText("4");
  const testRow = list.locator(".notif", { hasText: "Test notification" });
  await expect(testRow).toContainText("dashboard only");
  await testRow.getByRole("button", { name: /^Acknowledge/ }).click();
  await expect(badge).toHaveText("3");
  await expect(testRow).toHaveCount(0); // unread view hides it
  await page.getByRole("button", { name: "All", exact: true }).click();
  await expect(list.locator(".notif", { hasText: "Test notification" }))
    .toContainText("acknowledged");
});

test("notification actions are refused from another origin and validated", async ({
  request }) => {
  const cross = await request.post("/control/notifications", {
    headers: { Origin: "http://evil.example" }, data: { action: "ack-all" } });
  expect(cross.status()).toBe(403);
  const bad = await request.post("/control/notifications", { data: { action: "ack", id: -1 } });
  expect(bad.status()).toBe(400);
  const direct = await request.post(`${API}/api/notifications/ack-all`);
  expect(direct.status()).toBe(401); // the API itself still demands the token
});

test("missed-run recovery: plan, confirm step, one request only", async ({ page, request,
  consoleErrors }) => {
  void consoleErrors;
  await page.goto("/notifications");
  await ready(page);
  const panel = page.locator("[data-panel='recovery']");
  await expect(panel.getByText("can catch up")).toBeVisible();
  // a day with a successful run (the late run 10 h ago) is done: it is no longer listed
  await expect(panel.getByText("already completed")).toHaveCount(0);
  await expect(panel.getByText(/run did not start$/)).toBeVisible();
  await expect(panel.getByText("Cycle #2 (scheduled) was cut off")).toBeVisible();

  await panel.getByRole("button", { name: "Run missed cycle" }).click();
  await panel.getByRole("button", { name: "Cancel" }).click(); // backing out does nothing
  await panel.getByRole("button", { name: "Run missed cycle" }).click();
  await panel.getByRole("button", { name: /^Confirm: catch up \d{4}-\d{2}-\d{2}$/ }).click();
  await expect(panel.getByRole("status")).toContainText("Catch-up cycle for");
  await expect(panel.getByRole("button", { name: "Run missed cycle" })).toBeDisabled();

  const again = await request.post(`${API}/api/cycles/recover`,
    { headers: { "X-Nexus-Token": "nexus-e2e-token" } });
  expect(again.status()).toBe(429); // cooldown: a second tab cannot start another
  const noToken = await request.post(`${API}/api/cycles/recover`);
  expect(noToken.status()).toBe(401);
});

test("repository scan coverage: complete vs partial is explicit", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/repositories");
  await ready(page);
  const panel = page.locator("[data-panel='repo-health']");
  await page.getByRole("button", { name: "nexus-sandbox-fixture" }).click();
  await expect(panel.locator("[data-scan-result]")).toHaveAttribute("data-scan-result", "clean");
  await expect(panel.getByText("100% coverage")).toBeVisible();
  await expect(panel.getByText("20 of 20 checks completed")).toBeVisible();
  await page.getByRole("button", { name: "hydra-3d" }).click();
  await expect(panel.locator("[data-scan-result]")).toHaveAttribute("data-scan-result", "partial");
  await expect(panel.getByText("95% coverage")).toBeVisible();
  await expect(panel.getByText("confidence medium")).toBeVisible();
  await expect(panel.getByRole("list", { name: "Checks by category" })).toContainText("skipped");
});

test("finding triage: reason required, dismissed finding leaves the open list", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/repositories");
  await ready(page);
  const panel = page.locator("[data-panel='repo-health']");
  await page.getByRole("button", { name: "orbit-api" }).click();
  await expect(panel.locator(".row.finding")).toHaveCount(1);
  await panel.getByRole("button", { name: /^Dismiss finding F821/ }).click();
  const form = panel.getByRole("group", { name: "Dismiss F821" });
  await expect(form.getByRole("button", { name: "Confirm" })).toBeDisabled(); // no reason yet
  await form.getByLabel("Dismiss as").selectOption("accepted_risk");
  await form.getByLabel("Reason").fill("legacy module, scheduled for removal");
  await form.getByRole("button", { name: "Confirm" }).click();
  await expect(panel.getByRole("status")).toContainText("an accepted risk");
  await expect(panel.locator(".row.finding")).toHaveCount(0);
});

test("finding triage is refused from another origin and validated", async ({ request }) => {
  const cross = await request.post("/control/findings", {
    headers: { Origin: "http://evil.example" }, data: { id: 1, status: "false_positive" } });
  expect(cross.status()).toBe(403);
  const bad = await request.post("/control/findings", { data: { id: 1, status: "deleted" } });
  expect(bad.status()).toBe(400);
  const direct = await request.post(`${API}/api/findings/1/triage`,
    { data: { status: "false_positive", reason: "no token here" } });
  expect(direct.status()).toBe(401);
});

test("autonomy: approve a pending pull request with a note; badge and list update", async ({
  page, request, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/autonomy");
  await ready(page);
  const badge = page.locator(".nav-link[href='/autonomy'] .nav-badge");
  await expect(badge).toHaveText("2");
  const panel = page.locator("[data-panel='approvals']");
  await expect(panel.locator("[data-approval-status='pending']")).toHaveCount(2);
  const card = panel.locator("[data-approval-kind='open_pr']");
  await expect(card).toContainText("risk medium");
  await card.getByText("Diff (pinned: this exact change)").click();
  await expect(card.locator(".diff")).toContainText("15.0.4");
  const group = card.getByRole("group", { name: /Decide approval/ });
  await expect(group.getByRole("button", { name: "Approve" })).toBeEnabled(); // the note is optional
  await expect(group).toContainText("Answer by");
  await group.getByLabel("Note for the audit log (optional)").fill("patched version, CI will run");
  await group.getByRole("button", { name: "Approve" }).click();
  await expect(page.locator("[data-autonomy-message]")).toContainText("Approved #");
  await expect(panel.locator("[data-approval-status='pending']")).toHaveCount(1);
  await expect(badge).toHaveText("1");
  const all = await (await request.get(`${API}/api/approvals`)).json() as { kind: string;
    status: string }[];
  expect(all.find((a) => a.kind === "open_pr")?.status).toBe("approved");
  const jobs = await (await request.get(`${API}/api/jobs`)).json() as { kind: string }[];
  expect(jobs.some((j) => j.kind === "approval")).toBe(true); // queued for the worker
});

test("autonomy: repository policy is changed and audited", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/autonomy");
  await ready(page);
  const table = page.locator("[data-panel='repo-policies']");
  await table.getByRole("button", { name: "lumen-ai" }).click();
  const editor = page.locator("[data-panel='policy-editor']");
  await expect(editor).toContainText("3 · Assist");
  await editor.getByLabel("Mode").selectOption("1");
  await editor.getByLabel("Reason (kept in the audit log)").fill("pause this repo for now");
  await editor.getByRole("button", { name: "Save" }).click();
  await expect(page.locator("[data-autonomy-message]")).toContainText("Saved the policy");
  await expect(table.locator("tr", { hasText: "lumen-ai" })).toContainText("1 · Observe");
  await expect(page.locator("[data-panel='autonomy-history']"))
    .toContainText("pause this repo for now");
});

test("autonomy actions are refused from another origin and validated", async ({ request }) => {
  const cross = await request.post("/control/autonomy", {
    headers: { Origin: "http://evil.example" }, data: { action: "kill", reason: "from evil" } });
  expect(cross.status()).toBe(403);
  for (const data of [{ action: "global", mode: 9, reason: "bad mode" },
    { action: "repo", repo: "../../etc", reason: "path", fields: {} },
    { action: "repo", repo: "a/b", reason: "bad field", fields: { colour: "red" } },
    { action: "decide", id: "1; drop", decision: "approve", reason: "x" },
    { action: "teleport", reason: "unknown action" }]) {
    expect((await request.post("/control/autonomy", { data })).status(), JSON.stringify(data))
      .toBe(400);
  }
  const noReason = await request.post("/control/autonomy",
    { data: { action: "global", mode: 3, reason: "" } });
  expect(noReason.status()).toBe(400); // the API requires a reason too
  const direct = await request.post(`${API}/api/autonomy/kill`, { data: { reason: "no token" } });
  expect(direct.status()).toBe(401);
});

test("autonomy: kill switch needs confirmation, stops the agent and lowers the limit", async ({
  page, request, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/autonomy");
  await ready(page);
  const kill = page.locator("[data-panel='autonomy-kill']");
  await kill.getByRole("button", { name: "Engage kill switch…" }).click();
  const confirm = kill.getByRole("group", { name: "Confirm kill switch" });
  await expect(confirm.getByRole("button", { name: "Confirm" })).toBeDisabled();
  await confirm.getByLabel("Reason (kept in the audit log)").fill("end-to-end kill switch test");
  await confirm.getByRole("button", { name: "Confirm" }).click();
  await expect(page.locator("[data-agent-state]")).toHaveAttribute("data-agent-state", "stopped");
  await expect(kill.locator("[data-kill-state]")).toHaveAttribute("data-kill-state", "engaged");
  await expect(kill).toContainText("1 · Observe");
  await expect(kill).toContainText("Before kill switch");
  // restore for any later test: resume, then raise the limit again (an explicit act)
  expect((await request.post("/control/resume", {
    data: { reason: "restore after kill switch test", confirm: true },
  })).status()).toBe(200);
  expect((await request.post("/control/autonomy",
    { data: { action: "global", mode: 5, reason: "restore after test" } })).status()).toBe(200);
});

test("agents: live roles, a finished goal's tasks and messages, start and cancel", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/agents");
  await ready(page);
  await expect(page.locator("[data-agent-role]")).toHaveCount(10);
  await expect(page.locator("[data-agent-role='analyst']")).toHaveAttribute("data-agent-busy",
    "working");
  await expect(page.locator(".nav-link[href='/agents'] .nav-badge")).toHaveText("1");
  await page.locator("[data-goal-row='1'] button").click();
  await expect(page.locator("[data-goal-id='1'] .task-chain li")).toHaveCount(8);
  await expect(page.locator("[data-goal-id='1'] .task-chain li[data-task-status='succeeded']"))
    .toHaveCount(8);
  await expect(page.locator("[data-goal-id='1']")).toContainText("ReviewVerdict");

  await page.getByLabel("Repository", { exact: true }).selectOption(`nexus-e2e/atlas-web`);
  const start = page.getByRole("button", { name: "Start goal" });
  await expect(start).toBeDisabled(); // a reason is required
  await page.getByLabel("Reason for the goal").fill("weekly review");
  await start.click();
  await expect(page.locator("[data-agents-message]")).toHaveText("Goal #3 started.");
  await expect(start).toBeDisabled(); // the reason is cleared after a start
  await page.getByLabel("Reason for the goal").fill("weekly review again");
  await start.click();
  await expect(page.locator("[data-agents-message]")).toHaveText(
    "Goal #3 is already doing this.");
  await page.locator("[data-goal-row='3'] button").click();
  await expect(page.locator("[data-goal-id='3']")).toHaveAttribute("data-goal-status", "planned");
  await page.getByLabel("Reason to cancel").fill("not this week");
  await page.getByRole("button", { name: "Cancel goal" }).click();
  await expect(page.locator("[data-agents-message]")).toHaveText(
    "Cancellation of goal #3 requested.");
  await expect(page.getByRole("button", { name: "Cancelling…" })).toBeDisabled();
});

test("agent actions are refused from another origin and validated", async ({ request }) => {
  const cross = await request.post("/control/agents", {
    headers: { Origin: "http://evil.example" },
    data: { action: "start", kind: "repair", repository: "nexus-e2e/atlas-web",
      reason: "from evil" } });
  expect(cross.status()).toBe(403);
  for (const data of [{ action: "start", kind: "rewrite", repository: "a/b", reason: "kind" },
    { action: "start", kind: "repair", repository: "../../etc", reason: "path" },
    { action: "cancel", id: "1; drop", reason: "id" },
    { action: "teleport", reason: "unknown action" }]) {
    expect((await request.post("/control/agents", { data })).status(), JSON.stringify(data))
      .toBe(400);
  }
  const noReason = await request.post("/control/agents", { data: {
    action: "start", kind: "repair", repository: "nexus-e2e/atlas-web", reason: "" } });
  expect(noReason.status()).toBe(400);
  const direct = await request.post(`${API}/api/agents/goals`, { data: {
    kind: "repair", repository: "nexus-e2e/atlas-web", reason: "no token" } });
  expect(direct.status()).toBe(401);
});

test("memory: search, add an instruction, correct and forget", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/memory");
  await ready(page);
  await expect(page.locator("[data-memory-id]")).toHaveCount(5); // the replaced entry is hidden
  await expect(page.locator("[data-memory-count='instruction']")).toHaveText("1");
  await page.getByLabel("Search memory").fill("router api compatible");
  await page.getByRole("button", { name: "Search" }).click();
  await expect(page.locator("[data-memory-mode='search']")).toBeVisible();
  await expect(page.locator("[data-memory-id]").first()).toHaveAttribute("data-memory-kind",
    "instruction");

  await page.getByLabel("Memory repository").selectOption("nexus-e2e/orbit-api");
  const remember = page.getByRole("button", { name: "Remember" });
  await expect(remember).toBeDisabled();
  await page.getByLabel("Instruction text").fill("Never touch the billing migrations.");
  await remember.click();
  await expect(page.locator("[data-memory-message]")).toHaveText("Memory #7 stored.");
  await page.getByLabel("Instruction text").fill("Never touch the billing migrations.");
  await remember.click();
  await expect(page.locator("[data-memory-message]")).toHaveText("Memory #7 was already known.");

  await page.getByLabel("Search memory").fill("");
  await page.getByRole("button", { name: "Search" }).click();
  const bug = page.locator("[data-memory-id='5']");
  await bug.getByRole("button", { name: "Correct" }).click();
  await bug.getByLabel("Corrected text").fill("bandit B608 at app/db.py:42 is a false alarm: "
    + "the query uses bound parameters.");
  const save = bug.getByRole("button", { name: "Save correction" });
  await expect(save).toBeDisabled(); // a reason is required
  await bug.getByLabel("Reason to correct").fill("reviewed the query");
  await save.click();
  await expect(page.locator("[data-memory-message]")).toHaveText("Memory #5 corrected by #8.");
  await expect(page.locator("[data-memory-id='5']")).toHaveCount(0);
  const fixed = page.locator("[data-memory-id='8']");
  await fixed.getByRole("button", { name: "Forget" }).click();
  await fixed.getByLabel("Reason to forget").fill("no longer relevant");
  await fixed.getByRole("button", { name: "Forget for good" }).click();
  await expect(page.locator("[data-memory-message]")).toHaveText("Memory #8 forgotten.");
  await expect(page.locator("[data-memory-id='8']")).toHaveCount(0);
});

test("memory actions are refused from another origin, validated, and never store secrets", async ({
  request }) => {
  const cross = await request.post("/control/memory", {
    headers: { Origin: "http://evil.example" },
    data: { action: "add", kind: "instruction", content: "from evil" } });
  expect(cross.status()).toBe(403);
  for (const data of [{ action: "add", kind: "execution", content: "agents only" },
    { action: "add", kind: "instruction", content: "" },
    { action: "add", kind: "instruction", content: "x", repository: "../../etc" },
    { action: "correct", id: "1; drop", content: "x", reason: "bad id" },
    { action: "forget", id: 1, reason: "" },
    { action: "teleport" }]) {
    expect((await request.post("/control/memory", { data })).status(), JSON.stringify(data))
      .toBe(400);
  }
  const secret = await request.post("/control/memory", { data: { action: "add",
    kind: "instruction", content: `deploy with ghp_${"Z9y8X7w6V5u4T3s2R1q0".repeat(2)}` } });
  expect(secret.status()).toBe(400);
  expect(await secret.text()).not.toContain("Z9y8X7w6");
  const direct = await request.post(`${API}/api/memory`, { data: {
    kind: "instruction", content: "no token" } });
  expect(direct.status()).toBe(401);
});

test("integrations: a real test call verifies GitHub, leaves a receipt, and never claims more",
  async ({ page, consoleErrors }) => {
    void consoleErrors;
    await page.goto("/integrations");
    await ready(page);
    const gh = page.locator("[data-panel='integration-github']");
    await expect(gh.locator(".tested")).toHaveAttribute("data-tested", "never");
    await gh.getByRole("button", { name: "Test connection" }).click();
    await expect(gh.locator(".tested")).toHaveAttribute("data-tested", "ok");
    await expect(gh).toContainText("4321 / 5000 left");
    await expect(page.locator("[data-panel='integration-history']"))
      .toContainText("github · integration.test");
    // the real-send button asks first; cancelling sends nothing
    const notif = page.locator("[data-panel='integration-notifications']");
    await notif.getByRole("button", { name: "Send TEST notification…" }).click();
    await expect(notif.getByRole("alert")).toContainText("real message");
    await notif.getByRole("button", { name: "Cancel" }).click();
    await expect(notif.getByRole("alert")).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("e2e-not-a-token");
  });

test("integration tests are same-origin, allowlisted and token-protected", async ({ request }) => {
  const cross = await request.post("/control/integrations", {
    headers: { Origin: "http://evil.example" }, data: { target: "github" } });
  expect(cross.status()).toBe(403);
  for (const target of ["shell", "../github", 1, null]) {
    expect((await request.post("/control/integrations", { data: { target } })).status())
      .toBe(400);
  }
  expect((await request.post(`${API}/api/integrations/github/test`)).status()).toBe(401);
});

test("station strip opens the same views as the 3D stations, by keyboard", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/");
  await ready(page);
  const strip = page.getByRole("navigation", { name: "Command centre stations" });
  await expect(strip.getByRole("link")).toHaveCount(6);
  await strip.getByRole("link", { name: /Merge gate/ }).focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/autonomy$/);
  await expect(strip.getByRole("link", { name: /Merge gate/ }))
    .toHaveAttribute("aria-current", "true");
});
