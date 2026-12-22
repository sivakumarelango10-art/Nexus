import { ApiError } from "./api";

export interface VoiceStatus { available: boolean; max_seconds: number; setup: string | null }

/** `device` means a voice installed on this PC: the answer is private, or no key is stored. */
export interface SpeechPlan {
  message_id: number; engine: "sarvam" | "device"; private: boolean; language: string;
  parts: string[];
}

/** What a recording is about; the server refuses it when that is private. */
export interface DictationTarget { conversation: number | null; repository: string }

async function checked(response: Response): Promise<Response> {
  if (response.ok) return response;
  const data = (await response.json().catch(() => ({}))) as { detail?: unknown; error?: string };
  throw new ApiError(response.status, typeof data.detail === "string" ? data.detail
    : data.error ?? `the request failed (HTTP ${response.status})`);
}

export async function readVoice(signal?: AbortSignal): Promise<VoiceStatus> {
  return (await checked(await fetch("/control/voice", { signal, cache: "no-store" }))).json();
}

export async function transcribe(audio: Blob, target: DictationTarget, signal: AbortSignal):
  Promise<string> {
  const query = new URLSearchParams({
    ...(target.conversation ? { conversation: String(target.conversation) } : {}),
    ...(target.repository ? { repository: target.repository } : {}) });
  const response = await checked(await fetch(`/control/voice?${query}`, { method: "POST", signal,
    headers: { "Content-Type": audio.type || "audio/webm" }, body: audio }));
  return ((await response.json()) as { text: string }).text;
}

const speech = async (body: object, signal: AbortSignal) => checked(await fetch("/control/voice", {
  method: "POST", signal, headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body) }));

export async function speechPlan(id: number, signal: AbortSignal): Promise<SpeechPlan> {
  return (await speech({ action: "plan", message_id: id }, signal)).json();
}

export async function speechPart(id: number, part: number, signal: AbortSignal): Promise<Blob> {
  return (await speech({ action: "speak", message_id: id, part }, signal)).blob();
}

type VoiceLike = Pick<SpeechSynthesisVoice, "lang" | "localService" | "default">;

/** A voice that runs on this PC for the language. Browsers also list online voices, which would
 *  send the text away, so those are never used, not even when there is no other. */
export function deviceVoice<V extends VoiceLike>(voices: V[], language: string): V | null {
  const local = voices.filter((v) => v.localService);
  const norm = (lang: string) => lang.replace("_", "-").toLowerCase().replace(/^or\b/, "od");
  const base = norm(language).split("-")[0];
  const same = local.filter((v) => norm(v.lang).split("-")[0] === base);
  return same.find((v) => norm(v.lang) === norm(language)) ?? same.find((v) => v.default)
    ?? same[0] ?? null;
}

export function languageName(code: string): string {
  try {
    return new Intl.DisplayNames(["en"], { type: "language" }).of(
      (code.split("-")[0] ?? code).replace(/^od$/, "or")) ?? code;
  } catch {
    return code;
  }
}

/** Why the microphone did not start, with what to do about it. */
export function microphoneProblem(err: unknown): string {
  const name = err instanceof Error || err instanceof DOMException ? err.name : "";
  if (name === "NotAllowedError") {
    return "The browser blocked the microphone. Allow it for this page in the address bar, then try again.";
  }
  if (name === "NotFoundError") return "No microphone was found. Connect one, then try again.";
  if (name === "NotReadableError") return "Another program is using the microphone. Close it, then try again.";
  return "The microphone could not be started. Try again.";
}

/** Add dictated words to what is already typed. */
export function appendText(draft: string, words: string): string {
  return draft.trim() ? `${draft.trimEnd()} ${words}` : words;
}

const PREFIX = "nexus:voice-";
export function readFlag(name: "consent" | "read-answers"): boolean {
  try { return window.localStorage.getItem(PREFIX + name) === "yes"; } catch { return false; }
}
export function writeFlag(name: "consent" | "read-answers", on: boolean): void {
  try {
    if (on) window.localStorage.setItem(PREFIX + name, "yes");
    else window.localStorage.removeItem(PREFIX + name);
  } catch { /* storage is off: the choice lasts until the page is closed */ }
}
