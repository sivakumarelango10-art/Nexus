import { Fragment } from "react";
import { parseMessage, type ChatSource, type Inline } from "@/lib/chat";

function Inlines({ parts, sources }: { parts: Inline[]; sources: ChatSource[] }) {
  return parts.map((p, i) => {
    const source = p.kind === "cite" ? sources.find((s) => s.n === p.n) : undefined;
    if (source) {
      return <a key={i} className="chat-cite" href={source.href} target="_blank"
        rel="noopener noreferrer" title={source.label}
        aria-label={`Source ${source.n}: ${source.label} (opens a new tab)`}>{p.text}</a>;
    }
    return p.kind === "code" ? <code key={i}>{p.text}</code>
    : p.kind === "bold" ? <strong key={i}>{p.text}</strong> : <Fragment key={i}>{p.text}</Fragment>;
  });
}

/** A model's answer, rendered as text elements only (no HTML, links or images from a model). A
 *  source number links to the stored source it names; any other number stays plain text. */
export function MessageText({ text, sources }: { text: string; sources: ChatSource[] }) {
  return (
    <div className="chat-text">
      {parseMessage(text).map((b, i) => {
        if (b.kind === "code") {
          return <pre key={i} className="diff" tabIndex={0} aria-label="Code">{b.text}</pre>;
        }
        if (b.kind === "list") {
          const items = b.items.map((it, j) => <li key={j}><Inlines parts={it} sources={sources} /></li>);
          return b.ordered ? <ol key={i}>{items}</ol> : <ul key={i}>{items}</ul>;
        }
        return b.kind === "heading" ? <p key={i} className="chat-heading">
          <Inlines parts={b.inlines} sources={sources} /></p>
          : <p key={i}><Inlines parts={b.inlines} sources={sources} /></p>;
      })}
    </div>
  );
}
