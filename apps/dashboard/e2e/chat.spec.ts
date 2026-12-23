import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { API, expect, ready, test, trackCls } from "./fixtures";

const TOKEN = { headers: { "X-Nexus-Token": "nexus-e2e-token" } };
const thread = (page: Page) => page.locator("[data-panel='chat-thread']");
const answers = (page: Page) => page.locator(".chat-answer");

async function send(page: Page, text: string) {
  await page.getByLabel("Message", { exact: true }).fill(text);
  await page.keyboard.press("Enter");
}

test("chat: the best agent answers, says why, and a reload keeps the conversation", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await trackCls(page);
  await page.goto("/chat");
  await ready(page);
  await send(page, "How do I write a good regression test?");
  const answer = answers(page).last();
  await expect(answer).toHaveAttribute("data-status", "done");
  await expect(answer).toHaveAttribute("data-agent", "tester");
  await expect(answer.locator("header")).toContainText("Your message mentions");
  await expect(answer.locator("footer")).toContainText("Written by Groq");
  await expect(answer.locator("li")).toHaveCount(2);
  // the model's HTML is shown as text and never becomes an element
  await expect(answer).toContainText("<img src=x onerror=alert(1)>");
  await expect(answer.locator("img")).toHaveCount(0);
  await expect(page).toHaveURL(/\/chat\?c=\d+$/);
  await page.reload();
  await ready(page);
  await expect(page.locator(".chat-question")).toHaveText("How do I write a good regression test?");
  await expect(answers(page)).toHaveCount(1);
  await expect(page.locator(".chat-conv[aria-current]")).toContainText("How do I write");
  const cls = await page.evaluate(() => (window as unknown as { __cls: number }).__cls);
  expect(cls).toBe(0);
  const axe = await new AxeBuilder({ page }).exclude("canvas").analyze();
  expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
});

test("chat: the owner chooses the agent, and private details stay on this PC", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/chat");
  await ready(page);
  await page.getByLabel("Agent", { exact: true }).selectOption("security");
  await send(page, "What findings does lumen-ai have?"); // a private repository in the seed
  const answer = answers(page).last();
  await expect(answer).toHaveAttribute("data-status", "done");
  await expect(answer).toHaveAttribute("data-agent", "security");
  await expect(answer.locator("header")).toContainText("You chose this agent.");
  await expect(answer.locator("footer")).toContainText("Written on this PC");
  await expect(page.locator(".chat-privacy")).toContainText("stays on this PC");
  await expect(page.getByLabel("Keep on this PC")).toBeDisabled();
});

test("chat: asking for work starts nothing until the owner presses the button; STOP blocks it",
  async ({ page, request, consoleErrors }) => {
  void consoleErrors;
  const goals = async () => ((await (await request.get(`${API}/api/agents`)).json()) as {
    goals: unknown[] }).goals.length;
  const before = await goals();
  await page.goto("/chat");
  await ready(page);
  await send(page, "review atlas-web");
  const card = page.getByRole("group", { name: "Review atlas-web" });
  await expect(answers(page).last()).toHaveAttribute("data-status", "done");
  await expect(card).toContainText("Nothing has started yet.");
  expect(await goals()).toBe(before);
  try {
    expect((await request.post(`${API}/api/control/stop`, TOKEN)).status()).toBe(200);
    await expect(card).toContainText("Emergency STOP is on.");
    await expect(card.getByRole("button")).toHaveCount(0);
    await send(page, "why is that?"); // answers still work
    await expect(answers(page)).toHaveCount(2);
    await expect(answers(page).last()).toHaveAttribute("data-status", "done");
  } finally {
    expect((await request.post(`${API}/api/control/resume`, {
      ...TOKEN, data: { reason: "chat test finished", confirm: true } })).status()).toBe(200);
  }
  await card.getByRole("button", { name: "Start review" }).click();
  await expect(card).toContainText(/Started as goal #\d+\./);
  expect(await goals()).toBe(before + 1);
});

test("chat: stop an answer, ask again is offered, delete the conversation", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.goto("/chat");
  await ready(page);
  await send(page, "Write a regex function slowly");
  await expect(thread(page).getByText("Writing an answer")).toBeVisible();
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  await page.getByRole("button", { name: "Stop answer" }).click();
  await expect(answers(page).last()).toHaveAttribute("data-status", "cancelled");
  await expect(page.getByRole("button", { name: "Ask again" })).toBeVisible();
  const row = page.locator(".chat-convs li", { hasText: "Write a regex function slowly" });
  await row.getByRole("button", { name: /^Delete/ }).click();
  await row.getByRole("button", { name: "Delete for good" }).click();
  await expect(row).toHaveCount(0);
  await expect(page).toHaveURL(/\/chat$/);
});

test.describe("chat: a refused message", () => {
  test.use({ allowErrors: /422/ }); // the browser logs the refused request itself
  test("a credential is refused visibly and stays in the box", async ({ page, consoleErrors }) => {
    void consoleErrors;
    await page.goto("/chat");
    await ready(page);
    const text = `why does ghp_${"A1b2C3d4E5".repeat(4)} fail?`;
    await send(page, text);
    await expect(page.locator(".chat-problem")).toContainText("was not sent or saved");
    await expect(page.locator(".chat-problem")).toBeVisible();
    await expect(page.getByLabel("Message", { exact: true })).toHaveValue(text);
    await expect(page).toHaveURL(/\/chat$/);
  });
});

test("chat: a web answer shows its sources; private and stopped chats do not use the web", async ({
  page, request, consoleErrors }) => {
  void consoleErrors;
  await trackCls(page);
  await page.goto("/chat");
  await ready(page);
  await page.getByLabel("Search the web").check();
  await send(page, "What is the newest httpx? See https://docs.example/notes");
  const answer = answers(page).last();
  await expect(answer).toHaveAttribute("data-status", "done");
  const sources = answer.getByRole("region", { name: "Sources from the web" });
  await expect(sources.locator("li")).toHaveCount(3);
  await expect(sources).toContainText("nexus keys set TAVILY_API_KEY"); // no key in E2E
  const cite = answer.locator(".chat-text a.chat-cite"); // [9] names no source: no link
  await expect(cite).toHaveCount(2);
  for (const link of await answer.locator(".chat-cite, .chat-web li > a").all()) {
    expect(await link.getAttribute("href")).toMatch(/^https:\/\//);
    expect(await link.getAttribute("rel")).toBe("noopener noreferrer");
  }
  await sources.getByText("What it says").first().click();
  await expect(sources.locator("blockquote").first()).toBeVisible();
  await expect(answers(page).getByRole("group")).toHaveCount(await sources.locator("details").count());
  const axe = await new AxeBuilder({ page }).exclude("canvas").analyze();
  expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
  const cls = await page.evaluate(() => (window as unknown as { __cls: number }).__cls);
  expect(cls).toBe(0);

  await page.getByLabel("Keep on this PC").check();
  await expect(page.getByLabel("Search the web")).toBeDisabled();
  await expect(page.getByLabel("Search the web")).not.toBeChecked();
  await page.getByLabel("Keep on this PC").uncheck();
  try {
    expect((await request.post(`${API}/api/control/stop`, TOKEN)).status()).toBe(200);
    await expect(page.locator(".chat-privacy")).toContainText("the web is not used");
    await send(page, "Search the web for the newest httpx");
    await expect(answers(page)).toHaveCount(2);
    await expect(answers(page).last()).toHaveAttribute("data-status", "done");
    await expect(answers(page).last()).toContainText("Emergency STOP is on, so the web was not used.");
    await expect(answers(page).last().locator(".chat-web li")).toHaveCount(0);
  } finally {
    expect((await request.post(`${API}/api/control/resume`, {
      ...TOKEN, data: { reason: "web test finished", confirm: true } })).status()).toBe(200);
  }
});

test("chat: usable on a phone, nothing spills sideways", async ({ page, consoleErrors }) => {
  void consoleErrors;
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/chat");
  await ready(page);
  await send(page, "How do I write a good regression test?");
  await expect(answers(page).last()).toHaveAttribute("data-status", "done");
  const spill = await page.evaluate(() => document.documentElement.scrollWidth
    - document.documentElement.clientWidth);
  expect(spill).toBeLessThanOrEqual(0);
  await expect(page.getByRole("button", { name: "Send" })).toBeInViewport();
  const saved = page.locator(".chat-conv").first(); // the list under the chat is not squashed
  await saved.scrollIntoViewIfNeeded();
  await expect(saved).toBeInViewport({ ratio: 1 });
});

test("chat is refused from another origin and without the token", async ({ request }) => {
  const evil = { headers: { Origin: "http://evil.example" } };
  expect((await request.get("/control/chat", evil)).status()).toBe(403);
  expect((await request.post("/control/chat", { ...evil, data: { action: "ask", text: "x" } }))
    .status()).toBe(403);
  expect((await request.get(`${API}/api/chat/conversations`)).status()).toBe(401);
  expect((await request.get("/api/chat/conversations")).status()).not.toBe(200);
});
