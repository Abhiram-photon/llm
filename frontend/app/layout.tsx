import type { Metadata } from "next";
import type { ReactNode } from "react";
import Nav from "@/components/Nav";
import "./globals.css";

export const metadata: Metadata = {
  title: "Semantic Cache Gateway",
  description:
    "LLM gateway with L1 exact and L2 semantic caching, provider failover, and cost analytics.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className="dark">
      <body className="min-h-screen antialiased">
        <Nav />
        <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">{children}</main>
        <footer className="mx-auto max-w-7xl px-4 pb-8 text-xs text-zinc-600 sm:px-6">
          All figures come from the live gateway API. Demo key and admin token are
          local-only defaults from the environment.
        </footer>
      </body>
    </html>
  );
}
