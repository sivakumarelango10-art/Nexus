"use client";

import type { CSSProperties, ReactNode } from "react";
import { useFault } from "@/lib/client-stores";
import { stagger } from "@/lib/motion";
import { ErrorBoundary } from "./ErrorBoundary";

/** Fault injection for the error-boundary release gate: a test sets localStorage
 *  "nexus:fault" to a panel id and that panel (only) throws after hydration. */
function FaultProbe({ id }: { id: string }) {
  const fault = useFault(id);
  if (fault) throw new Error(`injected fault in ${id}`);
  return null;
}

/** Panel entry uses the `standard` token with a 30 ms stagger (CSS animation, see globals). */
export function Panel({ id, title, children, index = 0, className = "", actions }: {
  id: string;
  title: string;
  children: ReactNode;
  index?: number;
  className?: string;
  actions?: ReactNode;
}) {
  const style = { "--stagger": `${Math.round(stagger(index) * 1000)}ms` } as CSSProperties;
  return (
    <section className={`panel panel-enter ${className}`} aria-labelledby={`${id}-title`}
      data-panel={id} style={style}>
      <header className="panel-head">
        <h2 id={`${id}-title`}>{title}</h2>
        {actions}
      </header>
      <ErrorBoundary name={title}>
        <FaultProbe id={id} />
        {children}
      </ErrorBoundary>
    </section>
  );
}
