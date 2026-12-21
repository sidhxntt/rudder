/**
 * Wire types for the Rudder control plane.
 *
 * These are transcribed from the live OpenAPI document (`GET /openapi.json`),
 * schema by schema — not from the PRD data model, which is the *table* shape.
 * Where the two differ the API wins, because that is what arrives over the
 * wire. The differences that matter:
 *
 *   - `Deployment` has no `build_log_url`. The build log is a sub-resource at
 *     `GET /deployments/{id}/build-log` and it is an SSE stream, not a document.
 *   - `Deployment.image_tag` and `.commit_sha` are nullable: a deploy that dies
 *     before the clone resolves never gets either.
 *   - `Instance` carries no `wg_ip` in Phase 1 (there is no mesh yet).
 *   - `Service.build_config`, `.source_branch` and `.health_check_path` are
 *     non-null; `.source_repo` and `.start_command` are nullable.
 *   - `Variable` has no value field, by design. The control plane stores
 *     `value_encrypted` and no endpoint ever returns it.
 */

export type ServiceKind = "app" | "database" | "static";

export type DeploymentStatus =
  | "queued"
  | "building"
  | "deploying"
  | "live"
  | "failed"
  | "superseded";

export type InstanceStatus =
  | "starting"
  | "healthy"
  | "unhealthy"
  | "draining"
  | "stopped"
  | "unreachable";

export type NodeStatus =
  | "healthy"
  | "unreachable"
  | "draining";

export type DomainTargetType = "service" | "deployment";

/**
 * `GET /platform/runtime` → RuntimeTargetRead. Which runtime target this
 * control plane drives, and how far Rudder has verified it. Names and fixed
 * status strings only: never a cloud project, account, region, or domain.
 */
export interface RuntimeTarget {
  runtime: "docker" | "kubernetes";
  target: "docker" | "kind" | "gke" | "eks" | "aks";
  label: string;
  status: "verified" | "verified_historical" | "not_verified";
  status_label: string;
}

/** `GET /auth/me` → UserRead. */
export interface User {
  id: string;
  email: string;
  github_login: string | null;
  github_avatar_url: string | null;
  created_at: string;
}

/** `POST /auth/token` → TokenResponse. The token itself is deliberately unused
 *  in the browser: the same response sets an httpOnly `rudder_token` cookie and
 *  that is the only credential this app ever holds. */
export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

export interface Project {
  id: string;
  name: string;
  owner_id: string;
  created_at: string;
}

/** `GET /nodes` → NodeReadWithInstances. */
/** Computed on every read: `stale` means no heartbeat within `stale_after_seconds`. */
export type EffectiveNodeStatus = NodeStatus | "stale";

/**
 * What a node is for under the active runtime.
 * - `workload_host`: a Docker agent that runs workloads (Docker runtime).
 * - `local_agent`: a Docker agent while the Kubernetes runtime is active.
 *   Workloads run as Pods the cluster schedules; on Kind its row only anchors
 *   instance accounting for those Pods.
 * - `accounting_only`: a virtual row for a managed cluster (GKE, EKS, AKS).
 */
export type NodeRole = "workload_host" | "local_agent" | "accounting_only";

export interface Node {
  id: string;
  hostname: string;
  ip_address: string;
  /** The stored value. Use `effective_status` for display. */
  status: NodeStatus;
  effective_status: EffectiveNodeStatus;
  role: NodeRole;
  heartbeat_age_seconds: number | null;
  stale_after_seconds: number;
  cpu_total: number;
  memory_total_mb: number;
  cpu_allocated: number;
  memory_allocated_mb: number;
  last_heartbeat_at: string | null;
  created_at: string;
  reported_state: Record<string, unknown> | null;
  /** Current instances only: non-terminal, on a live or deploying release. */
  instances: Instance[];
  current_instance_count: number;
  healthy_instance_count: number;
  /** Rows kept for history that are not running anything now. */
  historical_instance_count: number;
}

export interface Environment {
  id: string;
  project_id: string;
  name: string;
  is_production: boolean;
  github_pr_number: number | null;
  created_at: string;
}

/** A traceable, read-only reference returned with an assistant response. */
export interface AssistantSource {
  label: string;
  href: string;
}

/** A session-local conversation turn. Assistant responses may cite sources. */
export interface AssistantTurn {
  role: "user" | "assistant";
  content: string;
  sources?: AssistantSource[];
}

/** Read-only assistant response for an environment-scoped conversation. */
export interface AssistantMessageResponse {
  /** False when the operator has not configured `OPENAI_API_KEY`. */
  enabled: boolean;
  /** Always true: the assistant never changes state. */
  read_only: true;
  /** False for a fixed server reply (assistant disabled, or an action request refused). */
  model_generated: boolean;
  /** The configured model name, sent even when no model produced the reply. */
  model: string;
  message: AssistantTurn;
}

export interface Service {
  id: string;
  environment_id: string;
  name: string;
  kind: ServiceKind;
  source_repo: string | null;
  source_branch: string;
  dockerfile_path: string | null;
  build_config: Record<string, unknown>;
  start_command: string | null;
  container_port: number;
  health_check_path: string;
  health_check_port: number | null;
  cpu_limit: number;
  memory_limit_mb: number;
  replica_count: number;
  canvas_x: number;
  canvas_y: number;
  created_at: string;
}

/**
 * Body of `POST /environments/{id}/services` (ServiceCreate), narrowed to the
 * fields the add-service panel sends. `name` is a DNS label (`NAME_PATTERN`).
 */
export interface ServiceCreate {
  name: string;
  source_repo?: string | null;
  source_branch?: string;
  container_port?: number;
  build_config?: { managed_image?: string };
}

/** `POST /environments/{id}/database-templates/{template}` path values. */
export type DatabaseTemplate = "postgres" | "redis" | "mysql";

/**
 * Body of `PATCH /services/{id}`.
 *
 * The API's own ServiceUpdate accepts every mutable column; this narrows it to
 * the two the canvas is allowed to touch. D6: layout is UI metadata, so the
 * only thing a drag may ever send is a position.
 */
export interface ServiceUpdate {
  name?: string;
  canvas_x?: number;
  canvas_y?: number;
}

/** No value. Ever. See the note at the top of this file. */
export interface Variable {
  id: string;
  service_id: string;
  key: string;
  is_reference: boolean;
  created_at: string;
}

export interface Deployment {
  id: string;
  service_id: string;
  status: DeploymentStatus;
  image_tag: string | null;
  commit_sha: string | null;
  error_message: string | null;
  /**
   * Why the release exists when it is not a deploy of source. `"operations"`:
   * the live image re-released to apply service operations (same commit).
   */
  reason?: string | null;
  created_at: string;
  became_live_at: string | null;
  /** Kubernetes: retention removed this superseded release; it cannot be restored. */
  pruned_at?: string | null;
}

export interface AdvisorDiagnosis {
  enabled: boolean;
  model_generated: true;
  diagnosis: string | null;
}

export interface AdvisorProposal {
  version: number;
  items: Array<{
    id: string;
    kind: "service" | "addon" | "variable";
    status: "proposed";
    payload: Record<string, unknown>;
  }>;
  external_requirements: string[];
}

export interface Instance {
  id: string;
  deployment_id: string;
  node_id: string;
  status: InstanceStatus;
  container_id: string | null;
  started_at: string | null;
  stopped_at: string | null;
}

export interface RuntimeMetric {
  captured_at: string;
  cpu_percent: number;
  memory_bytes: number;
  resolution_seconds: number;
}

export interface Domain {
  id: string;
  hostname: string;
  environment_id: string;
  target_type: DomainTargetType;
  service_id: string | null;
  deployment_id: string | null;
  is_system: boolean;
  tls_enabled: boolean;
  /**
   * The browser URL computed by the control plane (`services/domains.py`
   * `public_url`): scheme from `RUDDER_TLS_MODE` and this domain's TLS flag,
   * plus the Traefik port on the Docker runtime. Optional only so the UI keeps
   * working against a control plane that predates the field.
   */
  url?: string;
  created_at: string;
}

export interface GitHubImportStatus {
  configured: boolean;
  install_url: string | null;
  message: string;
}

export interface GitHubRepository {
  full_name: string;
  default_branch: string;
  private: boolean;
}

export interface GitHubInstallation {
  id: number;
  account_login: string;
  repository_selection: string;
}

export interface StarterTemplate {
  id: string;
  name: string;
  description: string;
  addons: string[];
}

export interface GitHubImportPreview {
  is_node_app: boolean;
  addons: string[];
  externally_managed: string[];
  compose_source: "repository" | "generated";
  compose_manifest: string;
  services: Array<{
    name: string;
    public_port: number | null;
    container_port: number | null;
    role: string;
    is_public: boolean;
  }>;
  processes: Array<{
    role: "web" | "worker" | "scheduler" | "realtime";
    command: string;
    source: "procfile" | "package_json";
  }>;
  /**
   * Rudder service name the public `web` member will get: the repository
   * name (suffixed on a repeat import), not its Compose name. Every other
   * member keeps its Compose name. Absent from older control planes.
   */
  app_service_name?: string;
}

export interface GitHubImportConfirmation {
  import_id: string;
  project_id: string;
  environment_id: string;
  app_service_id: string;
}

export interface GitHubImportStep {
  label: string;
  service_id: string;
  service_name: string | null;
  deployment_id: string | null;
  status: DeploymentStatus;
  error_message: string | null;
}

export interface GitHubImport extends GitHubImportConfirmation {
  repository: string;
  branch: string;
  steps: GitHubImportStep[];
}

/** Payload of the terminal `event: end` frame on the build-log stream. */
export type BuildOutcome = "succeeded" | "failed";

/** Derived, not stored. `Service` has no status column in the PRD data model. */
export type ServiceStatus = "live" | "building" | "failed" | "draining" | "unknown";

/** Durable Kubernetes operations intent and its latest observed result. */
export type OperationStatus =
  | "pending"
  | "progressing"
  | "healthy"
  | "degraded"
  | "failed"
  | "cancelled";

export type OperationKind =
  | "configure"
  | "scale"
  | "resources"
  | "autoscaling"
  | "placement"
  | "rollout"
  | "rollback"
  | "backup"
  | "restore"
  | "read_replica"
  | "storage"
  | "schedule"
  | "job"
  | "observability";

export interface ServiceOperation {
  id: string;
  service_id: string;
  kind: OperationKind;
  status: OperationStatus;
  requested: Record<string, unknown>;
  observed: Record<string, unknown>;
  error_message: string | null;
  created_at: string;
  completed_at: string | null;
}

export interface ServiceOperationsEnvelope {
  desired: Record<string, unknown>;
  observed: Record<string, unknown>;
  version: number;
  pending_reconciliation: boolean;
  updated_at: string;
  history: ServiceOperation[];
  /** Safe server-authored flags; command arguments and secrets are never exposed. */
  capabilities: ServiceOperationCapabilities;
  /** HTTP ETag used for safe compare-and-swap configuration patches. */
  etag: string | null;
}

/** Keys of `ServiceOperationCapabilities.unavailable_reasons`. */
export type OperationCapabilityName =
  | "operations"
  | "rollback"
  | "jobs"
  | "backup"
  | "restore"
  | "read_replicas"
  | "storage_expansion";

export interface ServiceOperationCapabilities {
  database_engine: string | null;
  data_role: string | null;
  /**
   * False when the active runtime would never apply scale, resources,
   * autoscaling, placement, rollout or observability intent for this service.
   */
  operations_available?: boolean;
  /** Restoring an immutable release through the operations API. */
  rollback_available?: boolean;
  job_commands_available: boolean;
  /** Only true when the control plane can expand this service's PVC safely. */
  storage_expansion_available?: boolean;
  /** Legacy combined flag. New clients must check each data action separately. */
  backup_restore_available?: boolean;
  /** Only true when Rudder has a configured physical backup destination. */
  backup_available?: boolean;
  /** Only true when Rudder supports a safe recovery-cluster cutover. */
  restore_available?: boolean;
  /** Only true when the configured primary supports managed SQL replicas. */
  read_replicas_available?: boolean;
  /** Why each control that is off is off, in words the dashboard can show. */
  unavailable_reasons?: Partial<Record<OperationCapabilityName, string>>;
}

export interface ServiceOperationsState {
  desired: Record<string, unknown>;
  observed: Record<string, unknown>;
  version: number;
  pending_reconciliation: boolean;
  updated_at: string;
  etag: string | null;
}

export interface ResourceOperationRequest {
  cpu_request?: string;
  cpu_limit?: string;
  memory_request_mb?: number;
  memory_limit_mb?: number;
}

export interface AutoscalingOperationRequest {
  min_replicas: number;
  max_replicas: number;
  target_cpu_percent?: number;
  target_memory_percent?: number;
}
