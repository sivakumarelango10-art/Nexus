import type { ReactNode } from "react";

/** Route transition (emphasis token, fade + 8 px) as a CSS animation: compositor-only and it
 *  honours prefers-reduced-motion from the very first frame, before hydration. The 3D stage
 *  lives in the root layout and is never remounted; its camera flies to the route's station. */
export default function Template({ children }: { children: ReactNode }) {
  return <div className="route">{children}</div>;
}
