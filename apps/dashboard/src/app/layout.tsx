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

export const viewport: Viewport = { themeColor: "#ffffff", colorScheme: "light" };

/** The rigged avatar (built by assets-src/avatar/build_avatar.py) and its low-tier LOD are
 *  detected on the server so the browser never requests a missing file (no 404 errors). */
function model(name: string): string | null {
  return existsSync(join(process.cwd(), "public", "models", name)) ? `/models/${name}` : null;
}

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <MotionRoot>
          <Shell avatarUrl={model("avatar.glb")} avatarLiteUrl={model("avatar-lod1.glb")}>{children}</Shell>
        </MotionRoot>
      </body>
    </html>
  );
}
