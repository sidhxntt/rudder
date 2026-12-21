/**
 * Human-readable renderings of control-plane responses. `--json` never comes
 * through here: it prints the response unchanged. Each formatter takes the raw
 * response and returns `undefined` when it does not have the expected shape,
 * so an unexpected payload still prints (as JSON) instead of being hidden.
 */

type Row = Record<string, unknown>;

const NONE = "—";

/** Columns padded to their widest cell, two spaces apart, no trailing spaces. */
export function formatTable(headers: string[], rows: string[][]): string {
  const widths = headers.map((header, column) => Math.max(header.length, ...rows.map(row => (row[column] ?? "").length)));
  const line = (cells: string[]) => cells.map((cell, column) => cell.padEnd(widths[column]!)).join("  ").trimEnd();
  return [line(headers), ...rows.map(line)].join("\n");
}

function isRow(value: unknown): value is Row {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function rows(value: unknown): Row[] | undefined {
  return Array.isArray(value) && value.every(isRow) ? value : undefined;
}

function str(value: unknown): string | undefined {
  return typeof value === "string" && value ? value : undefined;
}

function shortSha(sha: unknown): string {
  return typeof sha === "string" && sha ? sha.slice(0, 7) : NONE;
}

/** `2026-12-21 08:10 UTC`: unambiguous in a terminal, whatever the local zone. */
export function formatTimestamp(value: unknown): string {
  if (typeof value !== "string") return NONE;
  const time = Date.parse(value);
  if (Number.isNaN(time)) return NONE;
  return `${new Date(time).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

/**
 * The status word a deployment row shows, as the web console's deploy history
 * shows it: a failure names its stage. The deploy worker records `image_tag`
 * once an image exists, so a failed release with an image failed while being
 * released and one without never got past the build.
 */
export function deploymentStatusLabel(deployment: Row): string {
  const status = str(deployment.status) ?? "unknown";
  if (status === "failed") return deployment.image_tag ? "deploy failed" : "build failed";
  return status;
}

/**
 * The short labels the web console's deploy history shows beside a release:
 * `operations` for a re-release of the live image that applies service
 * operations (same commit), `pruned` for a superseded Kubernetes release that
 * retention removed and that can no longer be restored.
 */
export function deploymentLabels(deployment: Row): string[] {
  const labels: string[] = [];
  const reason = str(deployment.reason);
  if (reason) labels.push(reason);
  if (deployment.pruned_at) labels.push("pruned");
  return labels;
}

/** A superseded release that still has its image and was not pruned; the live one is not a candidate. */
export function isRestorable(deployment: Row): boolean {
  return deployment.status === "superseded" && Boolean(deployment.image_tag) && !deployment.pruned_at;
}

/** `GET /services/{id}/deployments` (newest first) as a table; `*` marks the live release. */
export function formatDeploymentHistory(value: unknown): string | undefined {
  const deployments = rows(value);
  if (!deployments) return undefined;
  if (!deployments.length) return "No deployments yet. Run `rudder deploy` to create the first release.";
  const table = formatTable(
    ["", "ID", "STATUS", "COMMIT", "LABEL", "CREATED"],
    deployments.map(deployment => [
      deployment.status === "live" ? "*" : "",
      str(deployment.id) ?? NONE,
      deploymentStatusLabel(deployment),
      shortSha(deployment.commit_sha),
      deploymentLabels(deployment).join(", ") || NONE,
      formatTimestamp(deployment.created_at),
    ]),
  );
  const notes = ["* live release."];
  if (deployments.some(isRestorable)) notes.push("Restore a superseded release with `rudder rollback ID`; nothing is rebuilt.");
  if (deployments.some(deployment => deployment.pruned_at)) notes.push("Pruned releases cannot be restored; redeploy their commit instead.");
  if (deployments.some(deployment => deployment.status === "failed")) notes.push("`rudder deployment ID` shows why a release failed.");
  return `${table}\n\n${notes.join("\n")}`;
}

/** `GET /deployments/{id}` and the rollback response, one field per line. */
export function formatDeployment(value: unknown): string | undefined {
  if (!isRow(value) || !str(value.id)) return undefined;
  const labels = deploymentLabels(value);
  const fields: Array<[string, string | undefined]> = [
    ["Deployment", str(value.id)],
    ["Status", deploymentStatusLabel(value) + (value.status === "live" ? " (serving traffic)" : "")],
    ["Commit", str(value.commit_sha)],
    ["Label", labels.length ? labels.join(", ") : undefined],
    ["Image", str(value.image_tag)],
    ["Created", value.created_at ? formatTimestamp(value.created_at) : undefined],
    ["Live since", value.became_live_at ? formatTimestamp(value.became_live_at) : undefined],
    ["Pruned", value.pruned_at ? `${formatTimestamp(value.pruned_at)}; cannot be restored, redeploy its commit instead` : undefined],
    ["Error", str(value.error_message)],
  ];
  const present = fields.filter((field): field is [string, string] => Boolean(field[1]));
  const width = Math.max(...present.map(([label]) => label.length));
  return present.map(([label, text]) => `${`${label}:`.padEnd(width + 2)}${text}`).join("\n");
}

function list(value: unknown, empty: string, headers: string[], cells: (row: Row) => string[]): string | undefined {
  const items = rows(value);
  if (!items) return undefined;
  if (!items.length) return empty;
  return formatTable(headers, items.map(cells));
}

export function formatProjects(value: unknown): string | undefined {
  return list(value, "No projects. Create one with `rudder project create NAME`.", ["NAME", "ID", "CREATED"], project => [
    str(project.name) ?? NONE, str(project.id) ?? NONE, formatTimestamp(project.created_at),
  ]);
}

export function formatEnvironments(value: unknown): string | undefined {
  return list(value, "No environments. Create one with `rudder env create NAME`.", ["NAME", "ID", "PRODUCTION", "PR", "CREATED"], environment => [
    str(environment.name) ?? NONE,
    str(environment.id) ?? NONE,
    environment.is_production === true ? "yes" : "no",
    typeof environment.github_pr_number === "number" ? `#${environment.github_pr_number}` : NONE,
    formatTimestamp(environment.created_at),
  ]);
}

function serviceSource(service: Row): string {
  const repo = str(service.source_repo);
  if (repo) return `${repo}@${str(service.source_branch) ?? "main"}`;
  const buildConfig = isRow(service.build_config) ? service.build_config : {};
  return str(buildConfig.managed_image) ?? str(buildConfig.image) ?? NONE;
}

export function formatServices(value: unknown): string | undefined {
  return list(value, "No services. Create one with `rudder service create NAME` or `rudder service template postgres`.", ["NAME", "KIND", "SOURCE", "PORT", "ID"], service => [
    str(service.name) ?? NONE,
    str(service.kind) ?? NONE,
    serviceSource(service),
    typeof service.container_port === "number" ? String(service.container_port) : NONE,
    str(service.id) ?? NONE,
  ]);
}

/** Variable values are never returned by the API, so only keys are listed. */
export function formatVariables(value: unknown): string | undefined {
  return list(value, "No variables. Set one with `rudder var set KEY VALUE`.", ["KEY", "TYPE"], variable => [
    str(variable.key) ?? NONE, variable.is_reference === true ? "reference" : "value",
  ]);
}

export function formatDomains(value: unknown): string | undefined {
  return list(value, "No domains.", ["URL", "TARGET", "SYSTEM", "ID"], domain => [
    str(domain.url) ?? (str(domain.hostname) ? `${domain.tls_enabled === true ? "https" : "http"}://${domain.hostname}` : NONE),
    domain.target_type === "deployment" ? `deployment ${str(domain.deployment_id) ?? NONE}` : `service ${str(domain.service_id) ?? NONE}`,
    domain.is_system === true ? "yes" : "no",
    str(domain.id) ?? NONE,
  ]);
}

export function formatNodes(value: unknown): string | undefined {
  return list(value, "No nodes have registered.", ["HOSTNAME", "STATUS", "ROLE", "INSTANCES", "CPU", "MEMORY", "HEARTBEAT", "ID"], node => [
    str(node.hostname) ?? NONE,
    str(node.effective_status) ?? str(node.status) ?? NONE,
    str(node.role) ?? NONE,
    typeof node.current_instance_count === "number" ? `${typeof node.healthy_instance_count === "number" ? node.healthy_instance_count : 0}/${node.current_instance_count} healthy` : NONE,
    typeof node.cpu_total === "number" ? `${typeof node.cpu_allocated === "number" ? node.cpu_allocated : 0}/${node.cpu_total}` : NONE,
    typeof node.memory_total_mb === "number" ? `${typeof node.memory_allocated_mb === "number" ? node.memory_allocated_mb : 0}/${node.memory_total_mb} MB` : NONE,
    typeof node.heartbeat_age_seconds === "number" ? `${Math.round(node.heartbeat_age_seconds)}s ago` : NONE,
    str(node.id) ?? NONE,
  ]);
}

export function formatWhoami(value: unknown): string | undefined {
  if (!isRow(value)) return undefined;
  const login = str(value.github_login);
  const email = str(value.email);
  if (!login && !email) return undefined;
  return `Signed in as ${login ?? email}${login && email ? ` (${email})` : ""}.`;
}

/** `Created service api (uuid).` for a create route's response. */
export function formatCreated(kind: string): (value: unknown) => string | undefined {
  return value => {
    if (!isRow(value) || !str(value.id)) return undefined;
    const label = str(value.name) ?? str(value.hostname);
    return label ? `Created ${kind} ${label} (${value.id}).` : `Created ${kind} ${value.id}.`;
  };
}

/** `POST /services/{id}/deploy` without `--follow`: the queued deployment and how to watch it. */
export function formatQueuedDeployment(value: unknown): string | undefined {
  if (!isRow(value) || !str(value.id)) return undefined;
  const id = str(value.id)!;
  return `Deployment ${id} ${str(value.status) ?? "queued"}.\nFollow it with \`rudder logs --deployment ${id} --follow\`, or check it with \`rudder deployment ${id}\`.`;
}

/** `POST /deployments/{id}/rollback`: the restored release is live again; nothing was rebuilt. */
export function formatRestored(value: unknown): string | undefined {
  if (!isRow(value) || !str(value.id)) return undefined;
  const commit = str(value.commit_sha) ? ` (${shortSha(value.commit_sha)})` : "";
  return `Restored deployment ${value.id}${commit}; it is ${str(value.status) ?? "live"}. No build was started.`;
}
