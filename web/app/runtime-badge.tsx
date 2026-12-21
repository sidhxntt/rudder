"use client";

import { useRuntimeTarget } from "@/lib/queries";
import type { RuntimeTarget } from "@/lib/types";

const STATUS_DOT: Record<RuntimeTarget["status"], string> = {
  verified: "bg-status-live",
  verified_historical: "bg-status-draining",
  not_verified: "bg-status-failed",
};

/**
 * Read-only: which runtime target this control plane drives, from
 * `GET /platform/runtime`. The server owns the wording, so the UI never claims
 * more verification than the documentation does (EKS and AKS are never
 * "verified" here). Renders nothing until the answer arrives, and nothing if
 * the control plane predates the endpoint.
 */
export function RuntimeBadge({ detailed = false }: { detailed?: boolean }) {
  const runtime = useRuntimeTarget();
  if (!runtime.data) return null;
  const { label, status, status_label: statusLabel } = runtime.data;

  if (detailed) {
    return (
      <span className="flex min-w-0 flex-col gap-xxs">
        <span className="rd-serif-sm flex items-center gap-sm text-heading-lg text-ink">
          <span aria-hidden className={`h-2 w-2 shrink-0 rounded-full ${STATUS_DOT[status]}`} />
          {label}
        </span>
        <span className="text-micro text-ink-mute">{statusLabel}</span>
      </span>
    );
  }

  return (
    <span
      title={statusLabel}
      aria-label={`Runtime target: ${label}. ${statusLabel}`}
      className="inline-flex shrink-0 items-center gap-xs rounded-full border border-hairline-strong px-sm py-xxs font-mono text-micro text-ink-mute"
    >
      <span aria-hidden className={`h-1.5 w-1.5 rounded-full ${STATUS_DOT[status]}`} />
      <span aria-hidden>runtime · {label}</span>
    </span>
  );
}
