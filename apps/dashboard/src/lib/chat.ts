import { ApiError } from "./api";

export interface ChatConversationRow {
  id: number; title: string; private: boolean; created_at: string; updated_at: string;
  messages?: number;
}

export interface ChatRoute {
  role?: string; title?: string; reason?: string; confidence?: number;
  method?: "manual" | "mention" | "rules" | "follow_up" | "model" | "default";
  repositories?: string[]; web?: boolean; note?: { text: string; href?: string; label?: string };
}

export interface ChatProposal {
  kind: "repo_review" | "repair"; repository: string; blocked: string | null;
}

/** Something an answer used: a page of this dashboard, or (kind "web") a numbered web source. */
export interface ChatSource {
  kind: string; label: string; href: string; n?: number; site?: string;
  origin?: "advisory" | "package" | "page" | "search"; date?: string | null; excerpt?: string;
  cited?: boolean;
}

export interface ChatMessageRow {
  id: number; role: "user" | "assistant"; agent: string | null; agent_title: string | null;
  status: "pending" | "done" | "cancelled" | "error"; content: string; route: ChatRoute;
  sources: ChatSource[];
  model: { provider?: string; model?: string; latency_ms?: number; private?: boolean;
    method?: "facts"; web?: { sources: number; notes: string[] } };
  proposal: ChatProposal | null; reply_to: number | null; created_at: string;
  finished_at: string | null;
}

export type ChatThread = Omit<ChatConversationRow, "messages"> & { messages: ChatMessageRow[] };

export type ChatAction =
  | { action: "ask"; text: string; conversation_id?: number; agent?: string; repository?: string;
      keep_local?: boolean; spoken?: boolean; web?: boolean }
  | { action: "cancel"; id: number }
  | { action: "delete"; id: number };

async function parse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    const data = (await response.json().catch(() => ({}))) as { detail?: unknown; error?: string };
    const detail = typeof data.detail === "string" ? data.detail : data.error;
    throw new ApiError(response.status, detail ?? `the request failed (HTTP ${response.status})`);
  }
  // a body cut off by an abort must reject: an empty stand-in would be taken for real data
  return (await response.json()) as T;
}

/** Conversations are read through the dashboard server too: the API wants the token for them. */
export async function readChat<T>(id: number | null, signal?: AbortSignal): Promise<T> {
  return parse<T>(await fetch(id === null ? "/control/chat" : `/control/chat?id=${id}`,
    { signal, cache: "no-store" }));
}

export async function chatAction<T = unknown>(body: ChatAction): Promise<T> {
  return parse<T>(await fetch("/control/chat", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }));
}

/** The web sources of an answer. The addresses come from what NEXUS read, never from the model's
 *  text, and only https ones become links. */
export function webSources(m: ChatMessageRow): (ChatSource & { n: number })[] {
  return m.sources.filter((s): s is ChatSource & { n: number } => s.kind === "web"
    && typeof s.n === "number" && /^https:\/\/[^/]/.test(s.href));
}

export const ORIGIN_LABEL: Record<NonNullable<ChatSource["origin"]>, string> = {
  advisory: "security advisory database", package: "package registry", page: "page you linked",
  search: "search result",
};

const PROVIDER: Record<string, string> = { groq: "Groq", gemini: "Gemini" };

/** Where the answer was written, in plain words. */
export function answeredBy(m: ChatMessageRow): string {
  if (m.model.method === "facts") return "From NEXUS records, no AI model used";
  if (!m.model.model) return "";
  const seconds = m.model.latency_ms === undefined ? ""
    : `, ${Math.max(1, Math.round(m.model.latency_ms / 1000))} s`;
  return m.model.provider === "ollama" ? `Written on this PC (${m.model.model}${seconds})`
    : `Written by ${PROVIDER[m.model.provider ?? ""] ?? m.model.provider} (${m.model.model}${seconds})`;
}

export const WORK_LABEL: Record<ChatProposal["kind"], { title: string; button: string }> = {
  repo_review: { title: "Review", button: "Start review" },
  repair: { title: "Repair", button: "Start repair" },
};

// ------------------------------------------------------------------ message text
export type Inline = { kind: "text" | "code" | "bold"; text: string }
  | { kind: "cite"; text: string; n: number };
export type Block =
  | { kind: "paragraph" | "heading"; inlines: Inline[] }
  | { kind: "list"; ordered: boolean; items: Inline[][] }
  | { kind: "code"; text: string };

export function parseInline(text: string): Inline[] {
  const out: Inline[] = [];
  let at = 0;
  for (const m of text.matchAll(/`([^`\n]+)`|\*\*([^*\n]+)\*\*|\[(\d{1,3})\]/g)) {
    if (m.index > at) out.push({ kind: "text", text: text.slice(at, m.index) });
    out.push(m[1] !== undefined ? { kind: "code", text: m[1] }
      : m[3] !== undefined ? { kind: "cite", text: m[0], n: Number(m[3]) }
      : { kind: "bold", text: m[2] ?? "" });
    at = m.index + m[0].length;
  }
  if (at < text.length) out.push({ kind: "text", text: text.slice(at) });
  return out;
}

const ITEM = /^\s*(?:([-*•])|(\d{1,3})[.)])\s+(.*)$/;

/** A small, safe subset of Markdown. The result is plain data rendered as text: a model's answer
 *  can never add HTML, an image or a link to the page. */
export function parseMessage(source: string): Block[] {
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  const flush = () => {
    if (paragraph.length) blocks.push({ kind: "paragraph", inlines: parseInline(paragraph.join("\n")) });
    paragraph = [];
  };
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? "";
    if (/^\s*```/.test(line)) {
      flush();
      const code: string[] = [];
      for (i += 1; i < lines.length && !/^\s*```\s*$/.test(lines[i] ?? ""); i += 1) {
        code.push(lines[i] ?? "");
      }
      blocks.push({ kind: "code", text: code.join("\n") });
      continue;
    }
    const item = ITEM.exec(line);
    if (item) {
      flush();
      const ordered = item[2] !== undefined;
      const last = blocks[blocks.length - 1];
      const inlines = parseInline(item[3] ?? "");
      if (last?.kind === "list" && last.ordered === ordered) last.items.push(inlines);
      else blocks.push({ kind: "list", ordered, items: [inlines] });
      continue;
    }
    const heading = /^#{1,6}\s+(.*)$/.exec(line);
    if (heading) {
      flush();
      blocks.push({ kind: "heading", inlines: parseInline(heading[1] ?? "") });
    } else if (line.trim() === "") flush();
    else paragraph.push(line);
  }
  flush();
  return blocks;
}
