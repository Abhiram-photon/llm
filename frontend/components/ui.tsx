import type { ReactNode } from "react";

export function Card({
  title,
  children,
  testId,
  className = "",
}: {
  title?: string;
  children: ReactNode;
  testId?: string;
  className?: string;
}) {
  return (
    <section
      data-testid={testId}
      className={`rounded-xl border border-edge bg-panel p-4 sm:p-5 ${className}`}
    >
      {title ? (
        <h2 className="mb-3 text-xs font-semibold uppercase tracking-wider text-zinc-500">
          {title}
        </h2>
      ) : null}
      {children}
    </section>
  );
}

export function ErrorBanner({ message, testId }: { message: string; testId?: string }) {
  return (
    <div
      data-testid={testId ?? "error-banner"}
      role="alert"
      className="rounded-xl border border-red-900/70 bg-red-950/40 px-4 py-3 text-sm text-red-300"
    >
      <span className="font-medium">Backend unavailable. </span>
      {message}
    </div>
  );
}

export function PageHeader({ title, sub }: { title: string; sub: string }) {
  return (
    <div className="mb-5">
      <h1 className="text-xl font-semibold text-zinc-50 sm:text-2xl">{title}</h1>
      <p className="mt-1 text-sm text-zinc-400">{sub}</p>
    </div>
  );
}

export const inputCls =
  "w-full rounded-md border border-edge bg-zinc-900 px-3 py-2 text-sm text-zinc-100 placeholder:text-zinc-600 outline-none focus:border-sky-600 focus:ring-1 focus:ring-sky-600";
export const labelCls = "mb-1 block text-xs font-medium text-zinc-400";
export const btnPrimary =
  "rounded-md bg-sky-600 px-4 py-2 text-sm font-medium text-white transition-colors hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-50";
export const btnGhost =
  "rounded-md border border-edge bg-zinc-900 px-3 py-1.5 text-xs font-medium text-zinc-300 transition-colors hover:bg-zinc-800 disabled:cursor-not-allowed disabled:opacity-50";
export const thCls =
  "px-3 py-2 text-left text-[11px] font-semibold uppercase tracking-wider text-zinc-500";
export const tdCls = "px-3 py-2 text-sm text-zinc-300";
