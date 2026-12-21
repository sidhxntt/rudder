import type { Metadata } from "next";
import { Fraunces, Inter_Tight } from "next/font/google";
import type { ReactNode } from "react";

// tokens.css first — it is the source of truth the Tailwind theme points at.
import "../styles/tokens.css";
import "./globals.css";
import { Providers } from "./providers";

/*
 * The brand's two faces (DESIGN.md), self-hosted by next/font at build time so
 * the console makes no request to Google at runtime. tokens.css reads the
 * variables through --rd-font-sans and --rd-font-serif; they are set on <html>
 * because :root is where those tokens resolve.
 */
const interTight = Inter_Tight({ subsets: ["latin"], variable: "--font-inter-tight", display: "swap" });
const fraunces = Fraunces({ subsets: ["latin"], axes: ["opsz"], variable: "--font-fraunces", display: "swap" });

export const metadata: Metadata = {
  title: "Rudder",
  description: "Self-hosted PaaS — canvas console",
};

/**
 * The app shell lives in `Providers`, not here: it must not render at all
 * without a session, and the gate that decides that is a client component.
 */
export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className={`${interTight.variable} ${fraunces.variable}`}>
      <body className="bg-surface text-ink antialiased">
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
