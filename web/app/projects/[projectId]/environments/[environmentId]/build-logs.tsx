"use client";

import { useEffect, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { ApiError, diagnoseBuildFailure, isNotFound, streamBuildLog } from "@/lib/api";
import { failedStage } from "@/lib/status";
import type { AdvisorDiagnosis } from "@/lib/types";
import type { Deployment } from "@/lib/types";

type Stream =
  | { phase: "idle" }
  | { phase: "waiting" }
  | { phase: "streaming" }
  | { phase: "ended"; outcome: string }
  | { phase: "missing" }
  | { phase: "error"; message: string };

const LOG_RETRY_MS = 1_000;
const MAX_LOG_RETRIES = 60;
const TERMINAL: ReadonlySet<Deployment["status"]> = new Set([
  "live",
  "failed",
  "superseded",
]);

/**
 * BUILD logs. Runtime logs (SSE `GET /services/{id}/runtime-log`) are a
 * separate tab, rendered by `runtime-logs.tsx`.
 *
 * One SSE subscription per selected deployment, opened on mount and aborted on
 * unmount or when the selection changes. A just-queued deployment has no log
 * file until its worker starts, so a 404 retries briefly rather than becoming a
 * permanent "no log" result. The stream ends by itself on the terminal `event:
 * end` frame and the connection is dropped right there, so a finished build
 * leaves no socket open.
 *
 * Disconnecting is safe by construction: the control plane tails a log *file*,
 * the deploy worker writes it, and the two share nothing else. Closing this
 * panel mid-build cannot stop the build.
 */
export function BuildLogs({ deployment }: { deployment: Deployment | null }) {
  const [lines, setLines] = useState<string[]>([]);
  const [stream, setStream] = useState<Stream>({ phase: "idle" });
  const [logAttempt, setLogAttempt] = useState(0);
  const [followOutput, setFollowOutput] = useState(true);
  const [copied, setCopied] = useState(false);
  const [diagnosis, setDiagnosis] = useState<AdvisorDiagnosis | null>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const statusRef = useRef<Deployment["status"] | null>(null);

  const deploymentId = deployment?.id ?? null;
  statusRef.current = deployment?.status ?? null;

  useEffect(() => {
    setLines([]);
    setDiagnosis(null);
    setLogAttempt(0);

    if (!deploymentId) setStream({ phase: "idle" });
  }, [deploymentId]);

  useEffect(() => {
    if (deployment?.status !== "failed" || lines.length === 0) return;
    void diagnoseBuildFailure(lines).then(setDiagnosis).catch(() => setDiagnosis(null));
  }, [deployment?.status, lines]);

  useEffect(() => {
    if (!deploymentId) {
      return;
    }

    setStream({ phase: "streaming" });
    const controller = new AbortController();
    let retryTimer: number | undefined;

    void streamBuildLog(
      deploymentId,
      {
        onLines: (batch) => setLines((current) => [...current, ...batch]),
        onEnd: (outcome) => setStream({ phase: "ended", outcome }),
      },
      controller.signal,
    ).catch((cause: unknown) => {
      if (controller.signal.aborted) return; // unmount, not a failure
      if (isNotFound(cause)) {
        if (!TERMINAL.has(statusRef.current ?? "failed") && logAttempt < MAX_LOG_RETRIES) {
          setStream({ phase: "waiting" });
          retryTimer = window.setTimeout(() => setLogAttempt((attempt) => attempt + 1), LOG_RETRY_MS);
          return;
        }
        setStream({ phase: "missing" });
        return;
      }
      // During a control-plane restart a healthy deployment can briefly see a
      // 5xx (or a browser-level network error) before its log endpoint comes
      // back. Treat that exactly like a not-yet-created log while the release
      // is non-terminal. Otherwise the panel gets permanently stuck on
      // "stream failed" even though Docker and the control plane recover.
      if (isTransientLogError(cause) && !TERMINAL.has(statusRef.current ?? "failed")) {
        if (logAttempt < MAX_LOG_RETRIES) {
          setStream({ phase: "waiting" });
          retryTimer = window.setTimeout(() => setLogAttempt((attempt) => attempt + 1), LOG_RETRY_MS);
          return;
        }
      }
      setStream({
        phase: "error",
        message: cause instanceof Error ? cause.message : "the log stream failed",
      });
    });

    return () => {
      controller.abort();
      if (retryTimer !== undefined) window.clearTimeout(retryTimer);
    };
  }, [deploymentId, logAttempt]);

  // Follow the tail only while output is still arriving and the operator has
  // not paused it to inspect an earlier step.
  useEffect(() => {
    if (stream.phase === "streaming" && followOutput) endRef.current?.scrollIntoView({ block: "end" });
  }, [followOutput, lines.length, stream.phase]);

  async function copyOutput() {
    if (!lines.length || !navigator.clipboard) return;
    await navigator.clipboard.writeText(lines.join("\n"));
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1_500);
  }

  if (!deployment) {
    return (
      <p className="px-lg py-md text-micro text-ink-faint">
        no deployments yet — nothing has been built
      </p>
    );
  }

  const header = buildLogStatus(stream, deployment);
  const stage = failedStage(deployment);

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="border-b border-hairline bg-surface-soft px-lg py-md">
        <div className="flex items-start justify-between gap-md">
          <div className="min-w-0">
            <p className="text-caption font-medium text-ink">Build logs</p>
            <div className="mt-xxs flex min-w-0 items-center gap-sm text-micro text-ink-mute">
              <span className="truncate font-mono">{deployment.image_tag ?? "source build"}</span>
              <span className="text-ink-faint" aria-hidden>·</span>
              <span className="shrink-0 font-mono text-ink-secondary">
                {deployment.commit_sha ? deployment.commit_sha.slice(0, 7) : "no commit"}
              </span>
            </div>
          </div>
          {header.label ? (
            <span
              data-testid="build-log-status"
              className={`inline-flex shrink-0 items-center gap-xs rounded-full border border-hairline bg-surface-inset px-sm py-xxs text-micro ${TONE_CLASS[header.tone]}`}
            >
              <span className="h-1.5 w-1.5 rounded-full bg-current" aria-hidden />
              {header.label}
            </span>
          ) : null}
        </div>
        <div className="mt-md flex items-center justify-between border-t border-hairline-faint pt-sm">
          <span className="font-mono text-micro text-ink-faint">
            $ rudder build {deployment.commit_sha?.slice(0, 7) ?? "source"}
          </span>
          <div className="flex items-center gap-xs">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setFollowOutput((following) => !following)}
              disabled={stream.phase !== "streaming"}
            >
              {followButtonLabel(stream, followOutput)}
            </Button>
            <Button variant="ghost" size="sm" onClick={() => void copyOutput()} disabled={!lines.length}>
              {copied ? "Copied" : "Copy"}
            </Button>
          </div>
        </div>
      </div>

      <div className="rd-scroll min-h-0 flex-1 overflow-auto bg-surface-inset py-md">
        {stream.phase === "waiting" ? (
          <LogNotice title="Waiting for builder" detail="The release is queued. Output will appear here as soon as the builder starts." />
        ) : null}

        {stream.phase === "streaming" && lines.length === 0 ? (
          <LogNotice title="Opening stream" detail="Connecting to the builder output…" live />
        ) : null}

        {stream.phase === "missing" ? (
          <LogNotice title="No build output" detail="This deployment never reached the builder." />
        ) : null}

        {stream.phase === "error" ? (
          <LogNotice title="Stream disconnected" detail={stream.message} tone="failed" />
        ) : null}

        <LogLines lines={lines} />

        {stream.phase === "ended" && lines.length === 0 ? (
          <LogNotice title="Log finished" detail="The release completed without emitting output." />
        ) : null}

        {deployment.status === "failed" && deployment.error_message ? (
          <div className="mx-lg mt-md rounded-md border border-status-failed/30 bg-status-failed/5 px-md py-sm">
            <p className="text-micro font-medium text-status-failed">
              {stage === "deploy" ? "Deploy failed" : "Build failed"}
            </p>
            <p className="pt-xxs font-mono text-micro leading-5 text-status-failed">{deployment.error_message}</p>
          </div>
        ) : null}

        {deployment.status !== "failed" && deployment.error_message ? (
          <div className="mx-lg mt-md rounded-md border border-hairline px-md py-sm">
            <p className="font-mono text-micro leading-5 text-ink-mute">{deployment.error_message}</p>
          </div>
        ) : null}

        {diagnosis?.enabled && diagnosis.diagnosis ? (
          <section className="mx-lg mt-md rounded-md border border-hairline-strong bg-surface-raised px-md py-sm" aria-label="Model-generated failure diagnosis">
            <p className="rd-label text-ink-mute">Model-generated diagnosis</p>
            <p className="pt-xxs text-micro text-ink-secondary">{diagnosis.diagnosis}</p>
            <p className="pt-xs text-micro text-ink-faint">This is a suggestion. The raw build log above is the source of truth.</p>
          </section>
        ) : null}

        <div ref={endRef} />
      </div>
    </div>
  );
}

/**
 * Numbered, level-tinted log lines. Shared by build and runtime logs.
 * `firstLine` is the 1-based number of `lines[0]`, so a view that keeps only
 * the tail of a long log still numbers lines by their place in it.
 */
export function LogLines({ lines, firstLine = 1 }: { lines: readonly string[]; firstLine?: number }) {
  return (
    <ol className="font-mono text-micro leading-5 text-ink-secondary">
      {lines.map((line, index) => {
        const level = logLevel(line);
        const number = firstLine + index;
        return (
          <li
            key={`${number}-${line}`}
            className="group grid grid-cols-[3.25rem_4.7rem_minmax(0,1fr)] gap-md px-lg py-px hover:bg-surface-soft/70"
          >
            <span className="select-none text-right text-ink-faint transition-colors group-hover:text-ink-mute">
              {String(number).padStart(3, "0")}
            </span>
            <span className={`select-none font-medium ${level.className}`}>[{level.label}]</span>
            <span className={`whitespace-pre-wrap break-words ${level.className}`}>{cleanLogMessage(line)}</span>
          </li>
        );
      })}
    </ol>
  );
}

export function LogNotice({
  title,
  detail,
  tone = "quiet",
  live = false,
}: {
  title: string;
  detail: string;
  tone?: "quiet" | "failed";
  live?: boolean;
}) {
  return (
    <div className="px-lg py-lg">
      <div className="flex items-center gap-sm">
        {live ? <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-status-live" aria-hidden /> : null}
        <p className={`text-caption font-medium ${tone === "failed" ? "text-status-failed" : "text-ink-secondary"}`}>
          {title}
        </p>
      </div>
      <p className={`pt-xxs text-micro ${tone === "failed" ? "text-status-failed" : "text-ink-faint"}`}>{detail}</p>
    </div>
  );
}

type LogLevel = {
  label: "INFO" | "WARN" | "ERROR" | "SUCCESS";
  className: string;
};

function logLevel(line: string): LogLevel {
  if (/\[(?:error|fatal)\]|\b(error|failed|fatal|cannot|could not)\b/i.test(line)) {
    return { label: "ERROR", className: "text-status-failed" };
  }
  if (/\[(?:warn|warning)\]|\b(warn|warning|deprecated)\b/i.test(line)) {
    return { label: "WARN", className: "text-status-building" };
  }
  if (/\[(?:success|done)\]|\b(done|success|completed|built|ready)\b/i.test(line)) {
    return { label: "SUCCESS", className: "text-status-live" };
  }
  return { label: "INFO", className: "text-ink-secondary" };
}

function cleanLogMessage(line: string): string {
  return line.replace(/^\s*\[(?:info|warn(?:ing)?|error|fatal|success|done)\]\s*/i, "") || " ";
}

type StatusTone = "quiet" | "building" | "live" | "failed";

const TONE_CLASS: Record<StatusTone, string> = {
  quiet: "text-ink-mute",
  building: "text-status-building",
  live: "text-status-live",
  failed: "text-status-failed",
};

/**
 * The log header's badge. The SSE `end` frame says only `succeeded` or
 * `failed` for the whole release, so the failed stage comes from the
 * deployment record (`failedStage`): a release whose image was built and then
 * failed its health check reads "deploy failed", never "build failed", and a
 * failure is never coloured as live.
 */
export function buildLogStatus(
  stream: Stream,
  deployment: Pick<Deployment, "status" | "image_tag">,
): { label: string; tone: StatusTone } {
  switch (stream.phase) {
    case "idle":
      return { label: "", tone: "quiet" };
    case "waiting":
      return { label: "waiting for builder…", tone: "quiet" };
    case "streaming":
      if (deployment.status === "deploying") return { label: "deploying…", tone: "building" };
      if (deployment.status === "queued" || deployment.status === "building") {
        return { label: "building…", tone: "building" };
      }
      return { label: "streaming…", tone: "quiet" };
    case "ended":
      if (stream.outcome === "failed" || deployment.status === "failed") {
        return { label: `${failedStage(deployment)} failed`, tone: "failed" };
      }
      if (stream.outcome === "succeeded") return { label: "deployed", tone: "live" };
      return { label: stream.outcome || "finished", tone: "quiet" };
    case "missing":
      if (deployment.status === "failed") return { label: `${failedStage(deployment)} failed`, tone: "failed" };
      return { label: "no log", tone: "quiet" };
    case "error":
      return { label: "stream failed", tone: "failed" };
  }
}

/** "Following" is only true while output is still arriving. */
export function followButtonLabel(stream: Stream, following: boolean): string {
  if (stream.phase === "streaming") return following ? "Following" : "Follow output";
  if (stream.phase === "ended") return "Log complete";
  return "Follow output";
}

export type { Stream as BuildLogStream };

export function isTransientLogError(cause: unknown): boolean {
  return (
    cause instanceof TypeError ||
    (cause instanceof ApiError && cause.status >= 500 && cause.status <= 599)
  );
}
