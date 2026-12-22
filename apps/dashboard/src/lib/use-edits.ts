"use client";

import { useState } from "react";

/** Form fields that follow the server until the owner changes them. Unsaved changes survive a
 *  refresh of the data; after a save they give way to the next answer from the server.
 *  `server` is the object the form shows: a new object means a new answer. */
export function useEdits<T extends object>(server: object) {
  const [state, setState] = useState<{ edits: Partial<T>; savedOver: object | null }>(
    { edits: {}, savedOver: null });
  const current = (s: typeof state) =>
    s.savedOver !== null && s.savedOver !== server ? {} as Partial<T> : s.edits;
  return {
    edits: current(state),
    edit: (patch: Partial<T>) => setState((s) =>
      ({ edits: { ...current(s), ...patch }, savedOver: null })),
    discard: () => setState({ edits: {}, savedOver: null }),
    saved: () => setState((s) => ({ ...s, savedOver: server })),
  };
}
