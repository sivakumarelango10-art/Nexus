"use client";

import { useId } from "react";

export const MIN_REASON = 5;
export const hasReason = (value: string) => value.trim().length >= MIN_REASON;

/** The reason every recorded decision needs. Says why its button is still off. */
export function ReasonField({ value, onChange, label = "Reason (kept in the audit log)" }: {
  value: string; onChange: (value: string) => void; label?: string;
}) {
  const hint = useId();
  return (
    <span className="reason">
      <input className="search" type="text" placeholder="Reason (kept in the audit log)"
        aria-label={label} aria-describedby={hint} maxLength={500} value={value}
        onChange={(e) => onChange(e.target.value)} />
      <span className="reason-hint" id={hint}>
        {hasReason(value) ? "" : `Needed: at least ${MIN_REASON} characters`}</span>
    </span>
  );
}
