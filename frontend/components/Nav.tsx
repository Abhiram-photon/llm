"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

import { API_URL } from "@/lib/api";

const LINKS = [
  { href: "/", label: "Overview", testId: "nav-overview" },
  { href: "/playground", label: "Playground", testId: "nav-playground" },
  { href: "/keys", label: "API Keys", testId: "nav-keys" },
  { href: "/explorer", label: "Cache Explorer", testId: "nav-explorer" },
];

export default function Nav() {
  const pathname = usePathname();
  let apiHost = API_URL;
  try {
    apiHost = new URL(API_URL).host;
  } catch {
    apiHost = API_URL;
  }
  return (
    <header className="sticky top-0 z-20 border-b border-edge bg-[#0c0e12]/95 backdrop-blur">
      <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-x-6 gap-y-2 px-4 py-3 sm:px-6">
        <Link href="/" data-testid="nav-home" className="flex items-center gap-2.5">
          <span aria-hidden className="flex h-8 w-8 items-center justify-center rounded-lg bg-sky-500/15 text-sky-400">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <ellipse cx="12" cy="5" rx="8" ry="3" />
              <path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5" />
              <path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3" />
            </svg>
          </span>
          <span className="leading-tight">
            <span className="block text-sm font-semibold text-zinc-100">Semantic Cache Gateway</span>
            <span className="block text-[11px] text-zinc-500">L1 exact · L2 semantic · provider failover</span>
          </span>
        </Link>
        <nav className="flex flex-wrap items-center gap-1" aria-label="Primary">
          {LINKS.map((l) => {
            const active = l.href === "/" ? pathname === "/" : pathname.startsWith(l.href);
            return (
              <Link
                key={l.href}
                href={l.href}
                data-testid={l.testId}
                aria-current={active ? "page" : undefined}
                className={`rounded-md px-3 py-1.5 text-sm transition-colors ${
                  active
                    ? "bg-zinc-800 font-medium text-white"
                    : "text-zinc-400 hover:bg-zinc-800/60 hover:text-zinc-100"
                }`}
              >
                {l.label}
              </Link>
            );
          })}
        </nav>
        <span className="ml-auto hidden items-center gap-1.5 text-xs text-zinc-500 sm:flex">
          <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" aria-hidden />
          API {apiHost}
        </span>
      </div>
    </header>
  );
}
