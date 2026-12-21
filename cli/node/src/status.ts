import { ApiError, type ApiClient } from "./client.js";

export type StatusRow = {
  service: { id: string; name: string; kind?: string | null; build_config?: { managed_by_service_id?: string } | null };
  deployments: Array<{ id?: string; status?: string | null; commit_sha?: string | null; error_message?: string | null; reason?: string | null; pruned_at?: string | null }>;
  instances: Array<{ deployment_id?: string; status?: string | null }>;
};

/**
 * `GET /platform/runtime`: which runtime target the control plane drives and
 * how far Rudder has verified it. The server owns the wording, so the CLI never
 * claims more than the documentation does (EKS and AKS are never "verified").
 */
export type RuntimeTarget = {
  runtime: "docker" | "kubernetes";
  target: "docker" | "kind" | "gke" | "eks" | "aks";
  label: string;
  status: "verified" | "verified_historical" | "not_verified";
  status_label: string;
};

/** Null when the control plane predates the endpoint (404); other errors propagate. */
export async function loadRuntimeTarget(api: Pick<ApiClient, "request">): Promise<RuntimeTarget | null> {
  try {
    return await api.request("GET", "/platform/runtime") as RuntimeTarget;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

type StatusAdvisorInput = {
  logs: string[];
  service_config: { source: "rudder-cli-status" };
};

type StatusDeployment = StatusRow["deployments"][number];

/**
 * The deployment a service is serving, plus a newer one still worth a mention.
 *
 * `GET /services/{id}/deployments` is newest first, but after a rollback the
 * newest row is the superseded release and an older one is live. The live
 * deployment is what the service is running, so it is the one reported; with
 * no live deployment the newest is. A newer in-flight or failed deployment is
 * returned as `latest`, because it explains what is about to change or what
 * just went wrong. A newer superseded one is history and is left out.
 */
export function currentDeployments(deployments: StatusRow["deployments"]): { current?: StatusDeployment; latest?: StatusDeployment } {
  const newest = deployments[0];
  const live = deployments.find(deployment => deployment.status === "live");
  const current = live ?? newest;
  const latest = newest && newest !== current && newest.status !== "superseded" && newest.status !== "live" ? newest : undefined;
  return { current, latest };
}

export function formatCompactStatus(rows: StatusRow[], runtime?: RuntimeTarget | null): string {
  const namesById = new Map(rows.map(({ service }) => [service.id, service.name]));
  const lines = rows.map(({ service, deployments, instances }) => {
    const { current, latest } = currentDeployments(deployments);
    const state = current?.status ?? "not deployed";
    const management = managedBy(service, namesById);
    const health = management ?? (current ? releaseHealth(current.id, instances) : undefined);
    const release = current ? releaseSummary(current) : undefined;
    const commit = release ? ` · ${release}` : "";
    const newer = latest ? ` · latest ${describe(latest)}` : "";
    const message = latest?.error_message ?? current?.error_message;
    const error = message ? `\n  ↳ ${shortError(message)}` : "";
    return `${service.name} · ${state}${health ? ` · ${health}` : ""}${commit}${newer}${error}`;
  });
  const header = `Rudder status · ${rows.length} service${rows.length === 1 ? "" : "s"}`;
  const runtimeLine = runtime ? [`Runtime · ${runtime.label} · ${runtime.status_label}`] : [];
  return [header, ...runtimeLine, ...lines].join("\n");
}

export function toStatusAdvisorInput(rows: StatusRow[]): StatusAdvisorInput {
  const namesById = new Map(rows.map(({ service }) => [service.id, service.name]));
  return {
    service_config: { source: "rudder-cli-status" },
    logs: rows.map(({ service, deployments, instances }) => {
      const { current, latest } = currentDeployments(deployments);
      const health = managedBy(service, namesById) ?? releaseHealth(current?.id, instances);
      const commit = current ? advisorRelease(current) : "";
      const newer = latest ? `, latest ${describe(latest)}` : "";
      const message = latest?.error_message ?? current?.error_message;
      const failure = message ? `, last error: ${shortError(message)}` : "";
      return `${service.name}: ${current?.status ?? "not deployed"}, ${health}${commit}${newer}${failure}`;
    }),
  };
}

function shortSha(sha: string): string {
  return sha.slice(0, 7);
}

function describe(deployment: StatusDeployment): string {
  const status = deployment.status ?? "unknown";
  const release = releaseSummary(deployment);
  return release ? `${release} ${status}` : status;
}

/**
 * The commit and release notes of one deployment, `ffe1150 (operations
 * re-release)`. An image service has no commit, so its notes stand alone
 * rather than being dropped with the missing SHA.
 */
export function releaseSummary(deployment: Pick<StatusDeployment, "commit_sha" | "reason" | "pruned_at">): string | undefined {
  const notes = releaseNotes(deployment);
  const parts = [deployment.commit_sha ? shortSha(deployment.commit_sha) : undefined, notes.length ? `(${notes.join(", ")})` : undefined];
  const summary = parts.filter(Boolean).join(" ");
  return summary || undefined;
}

function advisorRelease(deployment: StatusDeployment): string {
  const notes = releaseNotes(deployment);
  const label = notes.length ? ` (${notes.join(", ")})` : "";
  if (deployment.commit_sha) return `, commit ${shortSha(deployment.commit_sha)}${label}`;
  return notes.length ? `, ${notes.join(", ")}` : "";
}

/**
 * Why a release reads differently from an ordinary deploy of source. A
 * release that re-runs the live image to apply service operations (scale,
 * resources, ...) has the same commit or image as the deploy before it; say
 * so instead of showing what looks like a duplicate deploy. A release removed
 * by Kubernetes release retention can no longer be restored.
 */
export function releaseNotes(deployment: Pick<StatusDeployment, "reason" | "pruned_at">): string[] {
  const notes: string[] = [];
  if (deployment.reason === "operations") notes.push("operations re-release");
  else if (deployment.reason) notes.push(deployment.reason);
  if (deployment.pruned_at) notes.push("pruned");
  return notes;
}

/** ` (operations re-release)`, or an empty string for an ordinary release. */
export function reasonLabel(deployment: Pick<StatusDeployment, "reason" | "pruned_at">): string {
  const notes = releaseNotes(deployment);
  return notes.length ? ` (${notes.join(", ")})` : "";
}

function managedBy(service: StatusRow["service"], namesById: Map<string, string>): string | undefined {
  const ownerId = service.build_config?.managed_by_service_id;
  return ownerId ? `managed by ${namesById.get(ownerId) ?? "release owner"}` : undefined;
}

function releaseHealth(deploymentId: string | undefined, instances: StatusRow["instances"]): string {
  const current = deploymentId ? instances.filter(instance => instance.deployment_id === deploymentId) : [];
  const healthy = current.filter(instance => instance.status === "healthy").length;
  return `${healthy}/${current.length} release containers healthy`;
}

function shortError(message: string): string {
  const normalized = message.replace(/\s+/g, " ").trim();
  const marker = normalized.lastIndexOf("compose_error:");
  const useful = marker >= 0 ? normalized.slice(marker + "compose_error:".length).trim() : normalized;
  return useful.slice(0, 220);
}
