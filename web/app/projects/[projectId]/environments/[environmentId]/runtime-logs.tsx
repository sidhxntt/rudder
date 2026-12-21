"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { isNotFound, streamRuntimeLog } from "@/lib/api";

import { LogLines, LogNotice, isTransientLogError } from "./build-logs";

type Stream =
  | { phase: "connecting" }
  | { phase: "following" }
  | { phase: "reading" }
  | { phase: "snapshot" }
  | { phase: "waiting" }
  | { phase: "missing" }
  | { phase: "closed" }
  | { phase: "error"; message: string };

type Tail = { lines: string[]; dropped: number };

/** The worker collects runtime output on its loop, so a fresh log appears within seconds. */
export const RUNTIME_LOG_RETRY_MS = 3_000;
export const MAX_RUNTIME_LOG_RETRIES = 40;
/** A followed runtime log never ends; keep only its tail in the DOM. */
export const MAX_RUNTIME_LOG_LINES = 2_000;

const EMPTY: Tail = { lines: [], dropped: 0 };

/**
 * RUNTIME logs: what a service's running containers wrote, as collected by the
 * control plane (`GET /services/{id}/runtime-log`, SSE). Same transport and
 * framing as `build-logs.tsx`, with three differences the API forces:
 *
 * - A followed runtime log has no terminal frame. The stream stays open (the
 *   server sends keepalives) until this panel unmounts or the service changes.
 * - When the service has no running instance there is nothing to follow, so the
 *   panel reads the retained output once (`follow=false`) and says it is not
 *   running, instead of holding a socket open on a log that cannot grow.
 * - A 404 means nothing has been collected. While an instance is running that
 *   is expected for a few seconds (the worker has not collected a snapshot
 *   yet), so it retries; otherwise it is reported as "no runtime output".
 *
 * Logs are keyed by the service itself, so a Compose member reads its own
 * output even though its lifecycle belongs to the release's service.
 */
export function RuntimeLogs({
  serviceId,
  serviceName,
  running,
  maxLines = MAX_RUNTIME_LOG_LINES,
}: {
  serviceId: string;
  serviceName: string;
  running: boolean;
  /** How many of the most recent lines to keep on screen. */
  maxLines?: number;
}) {
  const [tail, setTail] = useState<Tail>(EMPTY);
  const [stream, setStream] = useState<Stream>({ phase: "connecting" });
  const [attempt, setAttempt] = useState(0);
  const [generation, setGeneration] = useState(0);
  const [followOutput, setFollowOutput] = useState(true);
  const [copied, setCopied] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);
  const retries = useRef({ key: "", count: 0 });

  useEffect(() => {
    // A different service, a service that started or stopped, or a manual
    // reconnect is a new read with a fresh retry budget.
    const key = `${serviceId}|${running}|${generation}`;
    if (retries.current.key !== key) retries.current = { key, count: 0 };

    // The server replays the collected log from its start on every request, so
    // each subscription starts from an empty view.
    setTail(EMPTY);
    setStream({ phase: "connecting" });
    const controller = new AbortController();
    let retryTimer: number | undefined;

    const canRetry = () => retries.current.count < MAX_RUNTIME_LOG_RETRIES;
    const retry = () => {
      retries.current.count += 1;
      setStream({ phase: "waiting" });
      retryTimer = window.setTimeout(() => setAttempt((current) => current + 1), RUNTIME_LOG_RETRY_MS);
    };

    void streamRuntimeLog(
      serviceId,
      {
        onOpen: () => setStream({ phase: running ? "following" : "reading" }),
        onLines: (batch) => {
          setTail((current) => {
            const lines = [...current.lines, ...batch];
            const overflow = lines.length - maxLines;
            return overflow > 0
              ? { lines: lines.slice(overflow), dropped: current.dropped + overflow }
              : { lines, dropped: current.dropped };
          });
        },
        onEnd: () => setStream({ phase: "snapshot" }),
      },
      controller.signal,
      { follow: running },
    )
      .then(() => {
        if (controller.signal.aborted) return;
        // A snapshot ends with its own frame (handled by onEnd). A followed
        // stream only ends when the server closes it — say so plainly.
        if (running) setStream({ phase: "closed" });
        else setStream((current) => (current.phase === "snapshot" ? current : { phase: "snapshot" }));
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return; // unmount or new selection, not a failure
        if (isNotFound(cause)) {
          if (running && canRetry()) return retry();
          setStream({ phase: "missing" });
          return;
        }
        if (isTransientLogError(cause) && canRetry()) return retry();
        setStream({
          phase: "error",
          message: cause instanceof Error ? cause.message : "the runtime log stream failed",
        });
      });

    return () => {
      controller.abort();
      if (retryTimer !== undefined) window.clearTimeout(retryTimer);
    };
  }, [serviceId, running, attempt, generation, maxLines]);

  useEffect(() => {
    if (stream.phase === "following" && followOutput) endRef.current?.scrollIntoView?.({ block: "end" });
  }, [followOutput, tail.lines.length, stream.phase]);

  async function copyOutput() {
    if (!tail.lines.length || !navigator.clipboard) return;
    await navigator.clipboard.writeText(tail.lines.join("\n"));
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1_500);
  }

  const canReconnect = stream.phase === "closed" || stream.phase === "error" || stream.phase === "missing";
  const empty = tail.lines.length === 0;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="border-b border-hairline bg-surface-soft px-lg py-md">
        <div className="flex items-start justify-between gap-md">
          <div className="min-w-0">
            <p className="text-caption font-medium text-ink">Runtime logs</p>
            <div className="mt-xxs flex min-w-0 items-center gap-sm text-micro text-ink-mute">
              <span className="truncate font-mono">{serviceName}</span>
              <span className="text-ink-faint" aria-hidden>·</span>
              <span className="shrink-0 text-ink-secondary">
                {running ? "running" : "not running"}
              </span>
            </div>
          </div>
          <span className={statusClass(stream)}>
            <span className="h-1.5 w-1.5 rounded-full bg-current" aria-hidden />
            {statusLine(stream)}
          </span>
        </div>
        <div className="mt-md flex items-center justify-between border-t border-hairline-faint pt-sm">
          <span className="truncate font-mono text-micro text-ink-faint">
            $ rudder logs {serviceName} --runtime{running ? " --follow" : ""}
          </span>
          <div className="flex items-center gap-xs">
            {canReconnect ? (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setGeneration((current) => current + 1)}
              >
                Reconnect
              </Button>
            ) : (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setFollowOutput((following) => !following)}
                disabled={stream.phase !== "following"}
              >
                {followOutput ? "Following" : "Follow output"}
              </Button>
            )}
            <Button variant="ghost" size="sm" onClick={() => void copyOutput()} disabled={empty}>
              {copied ? "Copied" : "Copy"}
            </Button>
          </div>
        </div>
      </div>

      <div className="rd-scroll min-h-0 flex-1 overflow-auto bg-surface-inset py-md">
        {!running && !empty ? (
          <p className="px-lg pb-sm text-micro text-ink-mute">
            No instance is running. This is the output Rudder retained from its last run.
          </p>
        ) : null}

        {stream.phase === "connecting" || (stream.phase === "reading" && empty) ? (
          <LogNotice title="Opening stream" detail="Connecting to the collected runtime output…" live />
        ) : null}

        {stream.phase === "waiting" ? (
          <LogNotice
            title="Waiting for output"
            detail="Rudder collects runtime output from running instances periodically. It will appear here once the first snapshot is collected."
            live
          />
        ) : null}

        {stream.phase === "missing" ? (
          <LogNotice
            title="No runtime output"
            detail={
              running
                ? "The service is running, but Rudder has not collected any output from it."
                : "Rudder has not collected any output for this service. Deploy it to start a running instance."
            }
          />
        ) : null}

        {stream.phase === "error" ? (
          <LogNotice title="Stream disconnected" detail={stream.message} tone="failed" />
        ) : null}

        {tail.dropped > 0 ? (
          <p className="px-lg pb-xs text-micro text-ink-faint">
            Showing the last {maxLines.toLocaleString("en-US")} lines. Use the CLI for the full log.
          </p>
        ) : null}

        <LogLines lines={tail.lines} firstLine={tail.dropped + 1} />

        {stream.phase === "following" && empty ? (
          <LogNotice title="Following" detail="Connected. New output appears here as Rudder collects it." live />
        ) : null}

        {stream.phase === "snapshot" && empty ? (
          <LogNotice
            title="No output"
            detail="No instance is running, and the runtime log Rudder retained for this service is empty."
          />
        ) : null}

        {stream.phase === "closed" ? (
          <LogNotice title="Stream closed" detail="The control plane closed the runtime log stream. Reconnect to resume." />
        ) : null}

        <div ref={endRef} />
      </div>
    </div>
  );
}

function statusClass(stream: Stream): string {
  const tone =
    stream.phase === "error"
      ? "text-status-failed"
      : stream.phase === "following"
        ? "text-status-live"
        : "text-ink-mute";
  return `inline-flex shrink-0 items-center gap-xs rounded-full border border-hairline bg-surface-inset px-sm py-xxs text-micro ${tone}`;
}

function statusLine(stream: Stream): string {
  switch (stream.phase) {
    case "connecting":
      return "connecting…";
    case "following":
      return "live";
    case "reading":
      return "reading…";
    case "snapshot":
      return "retained output";
    case "waiting":
      return "waiting for output…";
    case "missing":
      return "no log";
    case "closed":
      return "stream closed";
    case "error":
      return "stream failed";
  }
}
