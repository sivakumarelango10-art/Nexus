import { Fragment } from "react";
import { parseMessage, type Inline } from "@/lib/chat";

function Inlines({ parts }: { parts: Inline[] }) {
  return parts.map((p, i) => p.kind === "code" ? <code key={i}>{p.text}</code>
    : p.kind === "bold" ? <strong key={i}>{p.text}</strong> : <Fragment key={i}>{p.text}</Fragment>);
}

/** A model's answer, rendered as text elements only (no HTML, links or images from a model). */
export function MessageText({ text }: { text: string }) {
  return (
    <div className="chat-text">
      {parseMessage(text).map((b, i) => {
        if (b.kind === "code") {
          return <pre key={i} className="diff" tabIndex={0} aria-label="Code">{b.text}</pre>;
        }
        if (b.kind === "list") {
          const items = b.items.map((it, j) => <li key={j}><Inlines parts={it} /></li>);
          return b.ordered ? <ol key={i}>{items}</ol> : <ul key={i}>{items}</ul>;
        }
        return b.kind === "heading" ? <p key={i} className="chat-heading"><Inlines parts={b.inlines} /></p>
          : <p key={i}><Inlines parts={b.inlines} /></p>;
      })}
    </div>
  );
}
