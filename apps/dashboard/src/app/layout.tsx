import type { Metadata, Viewport } from "next";
import { existsSync } from "node:fs";
import { join } from "node:path";
import type { ReactNode } from "react";
import { MotionRoot } from "@/components/MotionRoot";
import { Shell } from "@/components/Shell";
import "./globals.css";

export const metadata: Metadata = {
  title: "NEXUS AI — Command Center",
  description: "Local-first autonomous software engineering agent",
};

export const viewport: Viewport = { themeColor: "#05080f", colorScheme: "dark" };

/** A licensed realistic avatar can be dropped at public/models/avatar.glb; it is detected on
 *  the server so the browser never requests a missing file (no 404 console errors). */
function avatarUrl(): string | null {
  return existsSync(join(process.cwd(), "public", "models", "avatar.glb"))
    ? "/models/avatar.glb" : null;
}

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <MotionRoot>
          <Shell avatarUrl={avatarUrl()}>{children}</Shell>
        </MotionRoot>
      </body>
    </html>
  );
}
