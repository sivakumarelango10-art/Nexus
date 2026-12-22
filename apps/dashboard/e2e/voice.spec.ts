import AxeBuilder from "@axe-core/playwright";
import type { Page } from "@playwright/test";
import { expect, ready, test } from "./fixtures";

test.use({ launchOptions: { args: ["--autoplay-policy=no-user-gesture-required"] } });

const HEARD = "How do I write a good regression test?";
const mic = (page: Page) => page.getByRole("button", { name: "Speak your message" });
const box = (page: Page) => page.getByLabel("Message", { exact: true });
const answer = (page: Page) => page.locator(".chat-answer").last();

/** Playwright's headless Chromium has no microphone at all, so a tone stands in for one. The page's
 *  own recorder, upload and the API behind it are real; only Sarvam is a fake. */
async function fakeMicrophone(page: Page) {
  await page.addInitScript(() => {
    navigator.mediaDevices.getUserMedia = async () => {
      const audio = new AudioContext();
      const tone = audio.createOscillator();
      const out = audio.createMediaStreamDestination();
      tone.connect(out);
      tone.start();
      return out.stream;
    };
  });
}

/** Counts sounds, and replaces this PC's voices with one local and one online voice. */
async function fakeSound(page: Page) {
  await page.addInitScript(() => {
    const w = window as unknown as { __played: number; __said: string[] };
    w.__played = 0;
    w.__said = [];
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function counted() { w.__played += 1; return play.call(this); };
    const voices = [{ lang: "en-IN", localService: false, default: true, name: "online" },
      { lang: "en-US", localService: true, default: false, name: "local" }];
    class Utterance { voice: { name: string } | null = null; lang = ""; onend: (() => void) | null = null;
      onerror = null; constructor(public text: string) {} }
    Object.defineProperty(window, "SpeechSynthesisUtterance", { value: Utterance });
    Object.defineProperty(window, "speechSynthesis", { value: { getVoices: () => voices,
      cancel: () => {}, addEventListener: () => {},
      speak: (u: Utterance) => { w.__said.push(`${u.voice?.name}: ${u.text}`);
        setTimeout(() => u.onend?.(), 50); } } });
  });
}
const played = (page: Page) => page.evaluate(() => (window as unknown as { __played: number }).__played);
const said = (page: Page) => page.evaluate(() => (window as unknown as { __said: string[] }).__said);

async function ask(page: Page, text: string) {
  await box(page).fill(text);
  await page.keyboard.press("Enter");
  await expect(answer(page)).toHaveAttribute("data-status", "done");
}

test("voice: a notice first, then speech lands in the box and nothing is sent by itself", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  let recordings = 0;
  page.on("request", (r) => { if (r.url().includes("/control/voice?")) recordings += 1; });
  await fakeMicrophone(page);
  await page.goto("/chat");
  await ready(page);
  await mic(page).click();
  const notice = page.getByRole("group", { name: "Before you use the microphone" });
  await expect(notice).toContainText("Sarvam, a cloud service");
  const axe = await new AxeBuilder({ page }).exclude("canvas").analyze();
  expect(axe.violations.filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => v.id)).toEqual([]);
  await notice.getByRole("button", { name: "Not now" }).click();
  await expect(notice).toHaveCount(0);
  await mic(page).click();
  await notice.getByRole("button", { name: "Use the microphone" }).click();
  await expect(page.locator(".chat-privacy")).toContainText("Listening, 1 of 30 seconds");
  await page.getByRole("button", { name: "Done" }).click();
  await expect(box(page)).toHaveValue(HEARD);
  await expect(box(page)).toBeFocused();
  await expect(page.locator(".chat-question")).toHaveCount(0); // the owner still decides
  expect(recordings).toBe(1);
  await box(page).fill("First this.");
  await mic(page).click(); // the notice is not repeated, and the draft is kept
  await expect(page.locator(".chat-privacy")).toContainText("Listening");
  await page.getByRole("button", { name: "Done" }).click();
  await expect(box(page)).toHaveValue(`First this. ${HEARD}`);
  await mic(page).click();
  await expect(page.locator(".chat-privacy")).toContainText("Listening");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(mic(page)).toBeEnabled();
  expect(recordings).toBe(2); // a cancelled recording is not sent
  await box(page).focus();
  await page.keyboard.press("Enter");
  await expect(answer(page)).toHaveAttribute("data-status", "done");
});

test("voice: general answers use Sarvam, private ones only a voice on this PC", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  const spoken: string[] = [];
  page.on("request", (r) => {
    if (r.url().endsWith("/control/voice") && r.method() === "POST") {
      spoken.push((r.postDataJSON() as { action: string }).action);
    }
  });
  await fakeSound(page);
  await page.goto("/chat");
  await ready(page);
  await ask(page, HEARD);
  expect(await played(page)).toBe(0); // reading aloud is off until chosen
  await answer(page).getByRole("button", { name: "Read aloud" }).click();
  await expect(answer(page).getByRole("button", { name: "Stop reading" })).toBeVisible();
  await expect(answer(page).getByRole("button", { name: "Read aloud" })).toBeVisible();
  expect(await played(page)).toBe(1);
  expect(await said(page)).toEqual([]);
  expect(spoken).toEqual(["plan", "speak"]);

  spoken.length = 0;
  await page.getByRole("button", { name: "New conversation" }).click();
  const repository = page.getByLabel("Repository", { exact: true });
  await repository.selectOption("nexus-e2e/lumen-ai");
  await expect(mic(page)).toBeDisabled(); // private: off before anything can be recorded
  await repository.selectOption("");
  await expect(mic(page)).toBeEnabled();
  await ask(page, "What findings does lumen-ai have?"); // private in the seed
  await expect(mic(page)).toBeDisabled();
  await expect(page.locator(".chat-privacy")).toContainText("the microphone is off");
  await answer(page).getByRole("button", { name: "Read aloud" }).click();
  await expect.poll(async () => (await said(page)).length).toBeGreaterThan(0);
  expect((await said(page)).every((line) => line.startsWith("local: "))).toBe(true);
  expect((await said(page)).join(" ")).toContain("The code is on the screen.");
  expect(spoken).toEqual(["plan"]); // no sound was requested from Sarvam
  expect(await played(page)).toBe(1);
});

test("voice: answers are read automatically when chosen, and the choice is remembered", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await fakeSound(page);
  await page.goto("/chat");
  await ready(page);
  await page.getByLabel("Read answers aloud").check();
  await ask(page, HEARD);
  await expect.poll(() => played(page)).toBe(1);
  await page.reload();
  await ready(page);
  await expect(page.getByLabel("Read answers aloud")).toBeChecked();
  await expect(answer(page)).toHaveAttribute("data-status", "done");
  await page.waitForTimeout(500);
  expect(await played(page)).toBe(0); // an old answer does not start talking on its own
});

test("voice: without a key the page says how to add one and chat still works", async ({
  page, consoleErrors }) => {
  void consoleErrors;
  await page.route("**/control/voice", (route) => route.fulfill({ json: { available: false,
    max_seconds: 30, setup: "uv run nexus keys set SARVAM_API_KEY" } }));
  await page.goto("/chat");
  await ready(page);
  await mic(page).click();
  await expect(page.locator(".chat-problem")).toContainText("uv run nexus keys set SARVAM_API_KEY");
  await ask(page, HEARD);
});

test.describe("voice: Sarvam fails", () => {
  test.use({ allowErrors: /503/ });
  test("the PC's voice takes over and says so", async ({ page, consoleErrors }) => {
    void consoleErrors;
    await fakeSound(page);
    await page.route("**/control/voice", async (route) => {
      const body = route.request().method() === "POST"
        ? route.request().postDataJSON() as { action: string } : null;
      if (body?.action !== "speak") return route.fallback();
      return route.fulfill({ status: 503, json: { detail: "The Sarvam credit is used up." } });
    });
    await page.goto("/chat");
    await ready(page);
    await ask(page, HEARD);
    await answer(page).getByRole("button", { name: "Read aloud" }).click();
    await expect(page.locator(".chat-problem")).toContainText("Reading with this PC's voice instead");
    await expect.poll(async () => (await said(page)).length).toBeGreaterThan(0);
  });
});
