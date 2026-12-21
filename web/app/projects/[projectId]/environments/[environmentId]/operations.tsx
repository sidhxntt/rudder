"use client";

import { useMemo, useState } from "react";

import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  useAutoscalingOperation,
  useBackupOperation,
  useDeleteScheduleOperation,
  useDeployments,
  useJobOperation,
  useObservabilityOperation,
  useOperationRollback,
  usePlacementOperation,
  useReadReplicasOperation,
  useResourcesOperation,
  useRolloutOperation,
  useScaleOperation,
  useScheduleOperation,
  useServiceOperations,
  useStorageOperation,
} from "@/lib/queries";
import { deploymentReasonTitle, restoreCandidates, shortAgo } from "@/lib/status";
import type { OperationStatus, Service, ServiceOperation } from "@/lib/types";

type RecordValue = Record<string, unknown>;

function record(value: unknown): RecordValue {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as RecordValue)
    : {};
}

function number(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function text(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : "Operation request failed. Reload and retry.";
}

const statusClass: Record<OperationStatus, string> = {
  pending: "text-status-building",
  progressing: "text-status-building",
  healthy: "text-status-live",
  degraded: "text-status-building",
  failed: "text-status-failed",
  cancelled: "text-ink-faint",
};

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="border-b border-hairline px-lg py-md">
      <h3 className="text-micro font-medium text-ink">{title}</h3>
      <div className="pt-sm">{children}</div>
    </section>
  );
}

/** Why a control is off, as the control plane worded it. */
function Unavailable({ reason }: { reason: string | undefined }) {
  if (!reason) return null;
  return <p className="pt-xs text-micro text-status-building">{reason}</p>;
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="block text-micro text-ink-mute">
      <span className="mb-xxs block">{label}</span>
      {children}
    </label>
  );
}

const selectClass =
  "rd-field h-8 px-sm py-xs font-mono text-micro";
const buttonClass =
  "rd-btn rd-btn-secondary h-8 px-md text-micro";

function OperationHistory({ history }: { history: ServiceOperation[] }) {
  if (history.length === 0) return <p className="text-micro text-ink-faint">No operations requested.</p>;
  return (
    <ul className="space-y-xs" aria-label="Operation history">
      {history.slice(0, 8).map((operation) => (
        <li key={operation.id} className="border-b border-hairline-faint pb-xs text-micro">
          <div className="flex items-center justify-between gap-sm">
            <span className="font-mono text-ink-secondary">{operation.kind.replaceAll("_", " ")}</span>
            <span className={statusClass[operation.status]}>{operation.status}</span>
          </div>
          {operation.error_message ? (
            <p className="pt-xxs text-status-failed">{operation.error_message}</p>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

/**
 * Controls only express declarative intent. The control plane records it first,
 * then the Kubernetes reconciler reports what was actually applied. No control
 * here treats a desired value as proof that a workload is healthy.
 */
export function Operations({ service }: { service: Service }) {
  const operations = useServiceOperations(service.id);
  const deployments = useDeployments(service.id);
  const scale = useScaleOperation(service.id);
  const resources = useResourcesOperation(service.id);
  const autoscaling = useAutoscalingOperation(service.id);
  const placement = usePlacementOperation(service.id);
  const rollout = useRolloutOperation(service.id);
  const rollback = useOperationRollback(service.id);
  const backup = useBackupOperation(service.id);
  const replicas = useReadReplicasOperation(service.id);
  const storage = useStorageOperation(service.id);
  const schedule = useScheduleOperation(service.id);
  const runJob = useJobOperation(service.id);
  const observability = useObservabilityOperation(service.id);
  const deleteSchedule = useDeleteScheduleOperation(service.id);

  const desired = operations.data?.desired ?? {};
  const observed = operations.data?.observed ?? {};
  const desiredResources = record(desired.resources);
  const desiredAutoscaling = record(desired.autoscaling);
  const desiredPlacement = record(desired.placement);
  const desiredRollout = record(desired.rollout);
  const desiredObservability = record(desired.observability);
  const runtime = record(observed.runtime);
  const observedRollout = record(observed.rollout);
  const observedObservability = record(observed.observability);
  const reconciliation = record(observed.reconciliation);
  const isApp = service.kind === "app";
  const capabilities = operations.data?.capabilities;
  // Default-deny: a flag the server omits is off. Each flag that is off comes
  // with the server's reason, which is shown next to the disabled control.
  const reasons = capabilities?.unavailable_reasons ?? {};
  const operationsAvailable = capabilities?.operations_available === true;
  const rollbackAvailable = capabilities?.rollback_available === true;
  const databaseEngine = capabilities?.database_engine ?? null;
  const managedDatabase = service.kind === "database" && databaseEngine !== null;
  const sqlDatabase = managedDatabase && ["postgres", "mysql", "mariadb"].includes(databaseEngine);
  const backupAvailable = managedDatabase && Boolean(capabilities?.backup_available);
  // The control plane always reports false today: a restore request is refused
  // with 422 because Rudder has no recovery-cluster cutover.
  const restoreAvailable = managedDatabase && capabilities?.restore_available === true;
  const readReplicasAvailable =
    sqlDatabase && capabilities?.data_role === "primary" && Boolean(capabilities?.read_replicas_available);
  const storageExpansionAvailable = managedDatabase && Boolean(capabilities?.storage_expansion_available);
  const dataOperationsAvailable =
    backupAvailable || readReplicasAvailable || storageExpansionAvailable;
  const jobCommandsAvailable = isApp && Boolean(capabilities?.job_commands_available);

  const [replicaValue, setReplicaValue] = useState(String(number(desired.replicas, service.replica_count)));
  const [cpuRequest, setCpuRequest] = useState(text(desiredResources.cpu_request));
  const [cpuLimit, setCpuLimit] = useState(text(desiredResources.cpu_limit, String(service.cpu_limit)));
  const [memoryRequest, setMemoryRequest] = useState(text(desiredResources.memory_request_mb));
  const [memoryLimit, setMemoryLimit] = useState(text(desiredResources.memory_limit_mb, String(service.memory_limit_mb)));
  const [autoscaleMin, setAutoscaleMin] = useState(String(number(desiredAutoscaling.min_replicas, 1)));
  const [autoscaleMax, setAutoscaleMax] = useState(String(number(desiredAutoscaling.max_replicas, 3)));
  const [rolloutStrategy, setRolloutStrategy] = useState<"rolling" | "blue_green" | "canary">(
    text(desiredRollout.strategy, "rolling") as "rolling" | "blue_green" | "canary",
  );
  const [canarySteps, setCanarySteps] = useState(
    Array.isArray(desiredRollout.canary_steps) ? desiredRollout.canary_steps.join(",") : "25,50,100",
  );
  const [nodeSelector, setNodeSelector] = useState(
    Object.entries(record(desiredPlacement.node_selector))
      .map(([key, value]) => `${key}=${String(value)}`)
      .join(","),
  );
  const [topologySpread, setTopologySpread] = useState(Boolean(desiredPlacement.topology_spread));
  const [antiAffinity, setAntiAffinity] = useState(Boolean(desiredPlacement.anti_affinity));
  const [maxUnavailable, setMaxUnavailable] = useState(
    desiredPlacement.max_unavailable === undefined || desiredPlacement.max_unavailable === null
      ? ""
      : String(desiredPlacement.max_unavailable),
  );
  const [retentionDays, setRetentionDays] = useState("7");
  const [readReplicas, setReadReplicas] = useState("1");
  const [storageCurrent, setStorageCurrent] = useState("");
  const [storageRequested, setStorageRequested] = useState("");
  const [jobCommand, setJobCommand] = useState("");
  const [scheduleCron, setScheduleCron] = useState("0 * * * *");
  const [scheduleCommand, setScheduleCommand] = useState("");
  const [prometheus, setPrometheus] = useState(Boolean(desiredObservability.prometheus));
  const [grafana, setGrafana] = useState(Boolean(desiredObservability.grafana));
  const [restoreCandidate, setRestoreCandidate] = useState<string | null>(null);

  // The live release is already serving, and a pruned one has no image left to
  // repoint to, so neither is offered (the API refuses a pruned restore).
  const restorableDeployments = useMemo(
    () => restoreCandidates(deployments.data ?? []),
    [deployments.data],
  );
  const hasPrunedRelease = (deployments.data ?? []).some((deployment) => Boolean(deployment.pruned_at));
  const schedules = Array.isArray(desired.schedules) ? desired.schedules : [];
  const mutationError = [
    scale.error,
    resources.error,
    autoscaling.error,
    placement.error,
    rollout.error,
    rollback.error,
    backup.error,
    replicas.error,
    storage.error,
    schedule.error,
    runJob.error,
    observability.error,
    deleteSchedule.error,
  ].find(Boolean);

  if (operations.isLoading) return <div className="px-lg py-md text-micro text-ink-faint">Loading operations…</div>;
  if (operations.isError) return <div className="px-lg py-md text-micro text-status-failed">{errorText(operations.error)}</div>;

  const observedStatus = text(record(runtime.workload).status, text(reconciliation.status, "unknown"));

  return (
    <div className="rd-scroll min-h-0 flex-1 overflow-auto" aria-label="Service operations">
      <section className="border-b border-hairline bg-surface-inset px-lg py-sm" aria-live="polite">
        <div className="flex items-center justify-between gap-sm text-micro">
          <span className="text-ink-secondary">Observed Kubernetes state</span>
          <span className={observedStatus === "healthy" ? "text-status-live" : "text-ink-mute"}>{observedStatus}</span>
        </div>
        <p className="pt-xxs text-micro text-ink-faint">
          {operations.data?.pending_reconciliation ? "Changes are waiting for reconciliation." : "Desired state is reconciled from the cluster."}
        </p>
        {!operationsAvailable ? (
          <p className="pt-xxs text-micro text-status-building" role="note">
            {reasons.operations ?? "The control plane has not confirmed that it can apply operations to this service."}
          </p>
        ) : null}
      </section>

      {isApp ? (
        <>
          <Section title="Run">
            <fieldset disabled={!operationsAvailable} className="disabled:opacity-60">
            <div className="grid grid-cols-2 gap-sm">
              <Field label="Manual replicas">
                <Input aria-label="Manual replicas" inputMode="numeric" value={replicaValue} onChange={(event) => setReplicaValue(event.target.value)} />
              </Field>
              <div className="flex items-end">
                <button type="button" className={buttonClass} disabled={scale.isPending} onClick={() => scale.mutate(Number(replicaValue))}>Apply scale</button>
              </div>
            </div>
            <div className="mt-sm grid grid-cols-2 gap-sm">
              <Field label="CPU request"><Input aria-label="CPU request" placeholder="500m" value={cpuRequest} onChange={(event) => setCpuRequest(event.target.value)} /></Field>
              <Field label="CPU limit"><Input aria-label="CPU limit" placeholder="1" value={cpuLimit} onChange={(event) => setCpuLimit(event.target.value)} /></Field>
              <Field label="Memory request (MB)"><Input aria-label="Memory request" inputMode="numeric" value={memoryRequest} onChange={(event) => setMemoryRequest(event.target.value)} /></Field>
              <Field label="Memory limit (MB)"><Input aria-label="Memory limit" inputMode="numeric" value={memoryLimit} onChange={(event) => setMemoryLimit(event.target.value)} /></Field>
            </div>
            <button type="button" className={`${buttonClass} mt-sm`} disabled={resources.isPending} onClick={() => resources.mutate({ cpu_request: cpuRequest || undefined, cpu_limit: cpuLimit || undefined, memory_request_mb: memoryRequest ? Number(memoryRequest) : undefined, memory_limit_mb: memoryLimit ? Number(memoryLimit) : undefined })}>Save resources</button>
            <div className="mt-md border-t border-hairline-faint pt-sm">
              <p className="text-micro text-ink-secondary">Autoscaling</p>
              <div className="mt-xs grid grid-cols-2 gap-sm"><Field label="Minimum"><Input aria-label="Minimum replicas" inputMode="numeric" value={autoscaleMin} onChange={(event) => setAutoscaleMin(event.target.value)} /></Field><Field label="Maximum"><Input aria-label="Maximum replicas" inputMode="numeric" value={autoscaleMax} onChange={(event) => setAutoscaleMax(event.target.value)} /></Field></div>
              <button type="button" className={`${buttonClass} mt-sm`} disabled={autoscaling.isPending} onClick={() => autoscaling.mutate({ min_replicas: Number(autoscaleMin), max_replicas: Number(autoscaleMax), target_cpu_percent: 80 })}>Apply autoscaling</button>
              <p className="pt-xs text-micro text-ink-faint">Autoscaling and manual replica intent are mutually exclusive in Kubernetes.</p>
            </div>
            </fieldset>
          </Section>

          <Section title="Release">
            <fieldset disabled={!operationsAvailable} className="disabled:opacity-60">
            <div className="grid grid-cols-[1fr_auto] gap-sm"><Field label="Rollout strategy"><select aria-label="Rollout strategy" className={selectClass} value={rolloutStrategy} onChange={(event) => setRolloutStrategy(event.target.value as "rolling" | "blue_green" | "canary")}><option value="rolling">rolling</option><option value="blue_green">blue/green (needs a traffic manager)</option><option value="canary">canary (needs a traffic manager)</option></select></Field><div className="flex items-end"><button type="button" className={buttonClass} disabled={rollout.isPending} onClick={() => rollout.mutate({ strategy: rolloutStrategy, canary_steps: rolloutStrategy === "canary" ? canarySteps.split(",").map((step) => Number(step.trim())).filter(Boolean) : undefined })}>Save rollout</button></div></div>
            {rolloutStrategy === "canary" ? <Field label="Canary steps (%)"><Input aria-label="Canary steps" className="mt-sm" value={canarySteps} onChange={(event) => setCanarySteps(event.target.value)} /></Field> : null}
            {rolloutStrategy !== "rolling" ? (
              <p className="pt-xs text-micro text-ink-faint">
                Rudder applies only rolling updates today. Blue/green and canary are recorded, then reported as
                degraded, because no traffic manager is enabled for the cluster.
              </p>
            ) : null}
            {text(observedRollout.reason) ? (
              <p className="pt-xs text-micro text-status-building">{text(observedRollout.reason)}</p>
            ) : null}
            </fieldset>
            <div className="mt-md border-t border-hairline-faint pt-sm">
              <p className="text-micro text-ink-secondary">Restore immutable release</p>
              <p className="pt-xxs text-micro text-ink-faint">
                Restoring a release repoints the existing immutable image. No source build is started.
              </p>
              {!rollbackAvailable ? <Unavailable reason={reasons.rollback} /> : null}
              <div className="mt-sm space-y-xs">
                {restorableDeployments.map((deployment) => (
                  <div key={deployment.id} className="flex items-center justify-between gap-sm">
                    <span className="flex min-w-0 items-baseline gap-sm">
                      <span
                        className="truncate font-mono text-micro text-ink-mute"
                        title={deployment.commit_sha ?? deployment.image_tag ?? deployment.id}
                      >
                        {deployment.commit_sha ? deployment.commit_sha.slice(0, 7) : deployment.image_tag ?? deployment.id}
                      </span>
                      {deployment.reason ? (
                        <span className="text-micro text-ink-mute" title={deploymentReasonTitle(deployment.reason)}>
                          {deployment.reason}
                        </span>
                      ) : null}
                      <span className="shrink-0 text-micro text-ink-faint">{shortAgo(deployment.created_at)}</span>
                    </span>
                    {restoreCandidate === deployment.id ? (
                      <div className="flex items-center gap-xs">
                        <button
                          type="button"
                          className={buttonClass}
                          onClick={() => setRestoreCandidate(null)}
                        >
                          Cancel
                        </button>
                        <button
                          type="button"
                          className={buttonClass}
                          disabled={rollback.isPending || !rollbackAvailable}
                          onClick={() => {
                            rollback.mutate(deployment.id);
                            setRestoreCandidate(null);
                          }}
                        >
                          Confirm restore without a build
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className={buttonClass}
                        disabled={rollback.isPending || !rollbackAvailable}
                        onClick={() => setRestoreCandidate(deployment.id)}
                      >
                        Restore
                      </button>
                    )}
                  </div>
                ))}
                {restorableDeployments.length === 0 ? (
                  <p className="text-micro text-ink-faint">
                    No earlier release to restore. The live release is already serving
                    {hasPrunedRelease ? ", and pruned releases cannot be restored; redeploy their commit instead" : ""}.
                  </p>
                ) : null}
              </div>
            </div>
          </Section>

          <Section title="Jobs & placement">
            <fieldset disabled={!operationsAvailable} className="disabled:opacity-60">
            <Field label="Node selector (key=value, comma separated)"><Input aria-label="Node selector" value={nodeSelector} onChange={(event) => setNodeSelector(event.target.value)} /></Field>
            <div className="mt-sm flex gap-md text-micro text-ink-mute"><label className="flex items-center gap-xs"><Checkbox checked={topologySpread} onChange={(event) => setTopologySpread(event.target.checked)} />spread across nodes</label><label className="flex items-center gap-xs"><Checkbox checked={antiAffinity} onChange={(event) => setAntiAffinity(event.target.checked)} />anti-affinity</label></div>
            <Field label="Maximum unavailable during maintenance"><Input aria-label="Maximum unavailable during maintenance" className="mt-sm" inputMode="numeric" min="1" placeholder="automatic" value={maxUnavailable} onChange={(event) => setMaxUnavailable(event.target.value)} /></Field>
            <button type="button" className={`${buttonClass} mt-sm`} disabled={placement.isPending} onClick={() => { const selector = Object.fromEntries(nodeSelector.split(",").map((part) => part.trim()).filter(Boolean).map((part) => { const [key, ...value] = part.split("="); return [key.trim(), value.join("=").trim()]; })); placement.mutate({ node_selector: selector, topology_spread: topologySpread, anti_affinity: antiAffinity, max_unavailable: maxUnavailable ? Number(maxUnavailable) : undefined }); }}>Apply placement</button>
            <p className="pt-xs text-micro text-ink-faint">Only meaningful with more than one replica. Leave blank to let Rudder keep at least N−1 replicas available.</p>
            </fieldset>
            {jobCommandsAvailable ? (
              <>
                <div className="mt-md border-t border-hairline-faint pt-sm"><Field label="One-off command (must be approved by the service template)"><Input aria-label="One-off command" placeholder="npm run migrate" value={jobCommand} onChange={(event) => setJobCommand(event.target.value)} /></Field><button type="button" className={`${buttonClass} mt-sm`} disabled={runJob.isPending || !jobCommand.trim()} onClick={() => runJob.mutate({ command: jobCommand.trim().split(/\s+/) })}>Run job</button></div>
                <div className="mt-md border-t border-hairline-faint pt-sm"><Field label="Schedule"><Input aria-label="Schedule cron" value={scheduleCron} onChange={(event) => setScheduleCron(event.target.value)} /></Field><Field label="Scheduled command"><Input aria-label="Scheduled command" className="mt-sm" placeholder="npm run cleanup" value={scheduleCommand} onChange={(event) => setScheduleCommand(event.target.value)} /></Field><button type="button" className={`${buttonClass} mt-sm`} disabled={schedule.isPending || !scheduleCommand.trim()} onClick={() => schedule.mutate({ cron: scheduleCron, command: scheduleCommand.trim().split(/\s+/) })}>Add schedule</button>{schedules.map((item) => { const entry = record(item); return <div key={String(entry.operation_id)} className="mt-xs flex justify-between text-micro text-ink-mute"><span>{text(record(entry.spec).cron, "schedule")}</span><button type="button" className="text-ink-faint hover:text-status-failed" onClick={() => deleteSchedule.mutate(String(entry.operation_id))}>remove</button></div>; })}</div>
              </>
            ) : (
              <p className="mt-md border-t border-hairline-faint pt-sm text-micro text-ink-faint">
                {reasons.jobs ?? "No approved one-off or scheduled commands are configured for this service."}
              </p>
            )}
          </Section>
        </>
      ) : null}

      {managedDatabase ? (
        <Section title="Data">
          <p className="text-micro text-ink-faint">
            Managed {databaseEngine} controls. Rudder shows only actions the control plane has confirmed
            are supported for this service.
          </p>

          {!dataOperationsAvailable ? (
            <p className="mt-sm text-micro text-ink-faint">
              Data operations are not available for this managed service.
            </p>
          ) : null}
          {/* One line per distinct reason, so a shared cause is said once. */}
          {[
            !backupAvailable ? reasons.backup : undefined,
            !readReplicasAvailable ? reasons.read_replicas : undefined,
            !storageExpansionAvailable ? reasons.storage_expansion : undefined,
          ]
            .filter((reason, index, all): reason is string => Boolean(reason) && all.indexOf(reason) === index)
            .map((reason) => <Unavailable key={reason} reason={reason} />)}

          {!restoreAvailable ? (
            <p className="mt-sm text-micro text-ink-faint">
              Database restore is not available in Rudder: it has no recovery-cluster cutover yet.
              {backupAvailable ? " Backups are taken, and recovering one into a new cluster" : " Recovering a backup"} is an
              operator procedure;{" "}
              <a
                className="underline underline-offset-2 hover:text-ink"
                href="https://github.com/sidhxntt/rudder/blob/main/docs/phases/phase-3.md#database-restore-drill-2026-12-21"
                target="_blank"
                rel="noreferrer"
              >
                see the restore drill
              </a>
              .
            </p>
          ) : null}

          {backupAvailable ? (
            <div className="mt-sm grid grid-cols-2 gap-sm">
              <Field label="Backup retention (days)">
                <Input
                  aria-label="Backup retention days"
                  inputMode="numeric"
                  value={retentionDays}
                  onChange={(event) => setRetentionDays(event.target.value)}
                />
              </Field>
              <div className="flex items-end">
                <button
                  type="button"
                  className={buttonClass}
                  disabled={backup.isPending}
                  onClick={() => backup.mutate(Number(retentionDays))}
                >
                  Create backup
                </button>
              </div>
            </div>
          ) : null}

          {readReplicasAvailable ? (
            <div className="mt-sm grid grid-cols-2 gap-sm">
              <Field label="Read replicas">
                <Input
                  aria-label="Read replicas"
                  inputMode="numeric"
                  value={readReplicas}
                  onChange={(event) => setReadReplicas(event.target.value)}
                />
              </Field>
              <div className="flex items-end">
                <button
                  type="button"
                  className={buttonClass}
                  disabled={replicas.isPending}
                  onClick={() => replicas.mutate(Number(readReplicas))}
                >
                  Request replicas
                </button>
              </div>
            </div>
          ) : null}

          {storageExpansionAvailable ? (
            <>
              <div className="mt-sm grid grid-cols-2 gap-sm">
                <Field label="Current storage (MB)">
                  <Input
                    aria-label="Current storage"
                    inputMode="numeric"
                    value={storageCurrent}
                    onChange={(event) => setStorageCurrent(event.target.value)}
                  />
                </Field>
                <Field label="Requested storage (MB)">
                  <Input
                    aria-label="Requested storage"
                    inputMode="numeric"
                    value={storageRequested}
                    onChange={(event) => setStorageRequested(event.target.value)}
                  />
                </Field>
              </div>
              <button
                type="button"
                className={`${buttonClass} mt-sm`}
                disabled={storage.isPending || !storageCurrent || !storageRequested}
                onClick={() =>
                  storage.mutate({
                    currentSizeMb: Number(storageCurrent),
                    requestedSizeMb: Number(storageRequested),
                  })
                }
              >
                Request storage expansion
              </button>
              <p className="pt-xs text-micro text-ink-faint">
                Volumes can grow but cannot safely shrink. Read replicas always remain private.
              </p>
            </>
          ) : null}
        </Section>
      ) : (
        <Section title="Data">
          <p className="text-micro text-ink-faint">
            Data controls are unavailable until Rudder confirms managed database capability for this service.
          </p>
        </Section>
      )}

      <Section title="Observability"><fieldset disabled={!operationsAvailable} className="disabled:opacity-60"><div className="flex gap-md text-micro text-ink-mute"><label className="flex items-center gap-xs"><Checkbox aria-label="Enable Prometheus" checked={prometheus} onChange={(event) => setPrometheus(event.target.checked)} />Prometheus</label><label className="flex items-center gap-xs"><Checkbox aria-label="Enable Grafana" checked={grafana} onChange={(event) => setGrafana(event.target.checked)} />Grafana</label></div><button type="button" className={`${buttonClass} mt-sm`} disabled={observability.isPending} onClick={() => observability.mutate({ prometheus, grafana })}>Save observability</button><p className="pt-xs text-micro text-ink-faint">Prometheus adds scrape annotations to the workload. Rudder does not deploy or manage Grafana; the Grafana option only records the request.</p>{text(observedObservability.prometheus) ? <p className="pt-xxs text-micro text-ink-mute">Observed: Prometheus {text(observedObservability.prometheus)}.</p> : null}</fieldset></Section>
      <Section title="Operation history"><OperationHistory history={operations.data?.history ?? []} /></Section>
      {mutationError ? <p role="alert" className="px-lg py-sm text-micro text-status-failed">{errorText(mutationError)}</p> : null}
    </div>
  );
}
