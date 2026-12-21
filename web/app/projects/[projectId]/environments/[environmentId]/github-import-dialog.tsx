"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { CloseIcon } from "@/components/ui/close-icon";
import {
  useConfirmGitHubImport,
  useGitHubBranches,
  useGitHubImport,
  useGitHubImportPreview,
  useGitHubImportStatus,
  useGitHubImportTemplates,
  useGitHubInstallations,
  useGitHubRepositories,
} from "@/lib/queries";
import { ensureLocalKubernetesRuntime } from "@/lib/local-kubernetes";
import type { GitHubImportStep } from "@/lib/types";

type Addon = string;
type Stage = "source" | "repository" | "services" | "release";

const STAGES: ReadonlyArray<{ id: Stage; label: string }> = [
  { id: "source", label: "Source" },
  { id: "repository", label: "Repository" },
  { id: "services", label: "Services" },
  { id: "release", label: "Release" },
];

function Step({ step }: { step: GitHubImportStep }) {
  const tone =
    step.status === "failed"
      ? "text-status-failed"
      : step.status === "live"
        ? "text-status-live"
        : "text-ink-mute";
  return (
    <li className="border-b border-hairline py-3 last:border-0">
      <div className="flex items-center justify-between gap-3 text-caption">
        <span className="text-ink">
          {step.label}
          {step.service_name ? ` · ${step.service_name}` : ""}
        </span>
        <span className={tone}>{step.status}</span>
      </div>
      {step.error_message ? (
        <p className="mt-1 text-caption text-status-failed">{step.error_message}</p>
      ) : null}
    </li>
  );
}

function StageMeter({ stage }: { stage: Stage }) {
  const activeIndex = STAGES.findIndex((entry) => entry.id === stage);
  return (
    <ol className="mt-6 grid grid-cols-4 border-y border-hairline" aria-label="Import progress">
      {STAGES.map((entry, index) => {
        const active = index === activeIndex;
        const complete = index < activeIndex;
        return (
          <li key={entry.id} className="min-w-0 py-md text-center">
            {/* The homepage's release trail: a ringed green dot per reached step. */}
            <span
              className={[
                "mx-auto grid h-[15px] w-[15px] place-items-center rounded-full ring-1",
                active ? "bg-accent/15 ring-accent" : complete ? "ring-accent/60" : "ring-hairline-strong",
              ].join(" ")}
              aria-hidden
            >
              <span className={["h-[5px] w-[5px] rounded-full", active || complete ? "bg-accent" : "bg-transparent"].join(" ")} />
            </span>
            <span className={[
              "mt-xs block truncate text-micro",
              active ? "text-ink" : complete ? "text-ink-secondary" : "text-ink-faint",
            ].join(" ")}><span className="font-mono text-ink-faint" aria-hidden>0{index + 1} </span>{entry.label}</span>
          </li>
        );
      })}
    </ol>
  );
}

function FormSelect({
  children,
  label,
  value,
  onChange,
}: {
  children: React.ReactNode;
  label: string;
  value: string | number;
  onChange: (value: string) => void;
}) {
  return (
    <label className="block text-caption text-ink-mute">
      {label}
      <select
        value={value}
        onChange={(event) => onChange(event.target.value)}
        className="rd-field mt-1 h-9 px-3 text-caption"
      >
        {children}
      </select>
    </label>
  );
}

/** Shown when the control plane lists no installation this user may use. */
const NO_USABLE_INSTALLATION_MESSAGE =
  "Rudder can use the GitHub App installed on your own personal GitHub account. Installations on organizations can only be used by the Rudder admin: install the App on your personal account, or ask the admin to import the repository.";

/*
 * No auto-redirect to GitHub here: a GitHub user whose App is installed on an
 * organization still gets an empty list (organization installations are
 * admin-only), so sending them to GitHub again would loop. Explain the rule
 * and keep the install link one deliberate click away.
 */
function NoUsableInstallation({ installUrl }: { installUrl: string | null }) {
  return (
    <div className="rounded-md border border-hairline bg-surface-raised p-md" role="status">
      <p className="text-caption font-medium text-ink">No GitHub connection you can use yet</p>
      <p className="mt-1 text-caption text-ink-mute">{NO_USABLE_INSTALLATION_MESSAGE}</p>
      {installUrl ? (
        <a
          href={installUrl}
          onClick={() => {
            try {
              window.sessionStorage.setItem(
                "rudder:github-import-return",
                `${window.location.pathname}${window.location.search}`,
              );
            } catch {
              // Storage can be unavailable; the install still works without the return path.
            }
          }}
          className="rd-btn rd-btn-secondary mt-md inline-flex h-8 w-fit px-md text-micro"
        >
          Install the GitHub App
        </a>
      ) : null}
    </div>
  );
}

export function GitHubImportDialog({
  triggerClassName = "",
  triggerLabel = "Import from GitHub",
}: {
  triggerClassName?: string;
  triggerLabel?: string;
}) {
  const router = useRouter();
  const search = useSearchParams();
  const [open, setOpen] = useState(false);
  const queryInstallation = search.get("installation_id");
  const queryImport = search.get("import");
  const [installationId, setInstallationId] = useState<number | null>(null);
  const [repository, setRepository] = useState<string | null>(null);
  const [branch, setBranch] = useState<string | null>(null);
  const [selectedAddons, setSelectedAddons] = useState<Addon[]>([]);
  const [selectedPublicServices, setSelectedPublicServices] = useState<string[]>([]);
  const [templateId, setTemplateId] = useState<string | null>(null);
  const [importId, setImportId] = useState<string | null>(null);
  const [stage, setStage] = useState<Stage>("source");
  const [isPreparingRuntime, setIsPreparingRuntime] = useState(false);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);

  const status = useGitHubImportStatus();
  const templates = useGitHubImportTemplates();
  const installations = useGitHubInstallations(open && Boolean(status.data?.configured));
  const repositories = useGitHubRepositories(
    open && status.data?.configured ? installationId : null,
  );
  const branches = useGitHubBranches(
    open && status.data?.configured ? installationId : null,
    repository,
  );
  const preview = useGitHubImportPreview(
    open && status.data?.configured ? installationId : null,
    repository,
    stage === "services" || stage === "release" ? branch : null,
    templateId,
  );
  const confirm = useConfirmGitHubImport();
  const imported = useGitHubImport(importId);

  useEffect(() => {
    const requestedId = Number(queryInstallation);
    const rows = installations.data ?? [];
    if (
      Number.isSafeInteger(requestedId) &&
      requestedId > 0 &&
      rows.some((row) => row.id === requestedId)
    ) {
      setInstallationId(requestedId);
      return;
    }
    if (installationId && rows.some((row) => row.id === installationId)) return;
    setInstallationId(rows[0]?.id ?? null);
  }, [installationId, installations.data, queryInstallation]);

  useEffect(() => {
    if (queryInstallation) setOpen(true);
  }, [queryInstallation]);

  useEffect(() => {
    if (queryImport === "github") setOpen(true);
  }, [queryImport]);

  useEffect(() => {
    const rows = repositories.data ?? [];
    if (repository && rows.some((row) => row.full_name === repository)) return;
    setRepository(rows[0]?.full_name ?? null);
  }, [repositories.data, repository]);

  useEffect(() => {
    const rows = branches.data ?? [];
    if (branch && rows.includes(branch)) return;
    const defaultBranch = repositories.data?.find(
      (row) => row.full_name === repository,
    )?.default_branch;
    setBranch(rows.includes(defaultBranch ?? "") ? defaultBranch ?? null : rows[0] ?? null);
  }, [branch, branches.data, repositories.data, repository]);

  useEffect(() => {
    if (preview.data?.compose_source !== "generated") {
      setSelectedAddons([]);
      return;
    }
    const template = templates.data?.find((entry) => entry.id === templateId);
    const suggested = template?.addons ?? preview.data.addons;
    setSelectedAddons(suggested.filter((addon) => preview.data?.addons.includes(addon)));
  }, [preview.data, templateId, templates.data]);

  useEffect(() => {
    setSelectedPublicServices(
      (preview.data?.services ?? [])
        .filter((service) => service.is_public && service.role === "web")
        .map((service) => service.name),
    );
  }, [preview.data]);

  const canContinueRepository = Boolean(installationId && repository && branch);
  // The control plane names the route-owning application (the first public
  // `web` member) after the repository; every other member keeps its Compose
  // name. Show that before anything is created.
  const appComposeService = preview.data?.services.find(
    (service) => service.role === "web" && selectedPublicServices.includes(service.name),
  )?.name;
  const appServiceName = preview.data?.app_service_name;
  const canConfirm = Boolean(
    installationId &&
      repository &&
      branch &&
      preview.data &&
      preview.data.services.some(
        (service) => service.role === "web" && selectedPublicServices.includes(service.name),
      ) &&
      !isPreparingRuntime &&
      !confirm.isPending,
  );

  function reset() {
    setRepository(null);
    setBranch(null);
    setSelectedAddons([]);
    setSelectedPublicServices([]);
    setTemplateId(null);
    setImportId(null);
    setStage("source");
    setIsPreparingRuntime(false);
    setBootstrapError(null);
    confirm.reset();
  }

  function toggleAddon(addon: Addon) {
    setSelectedAddons((current) =>
      current.includes(addon) ? current.filter((item) => item !== addon) : [...current, addon],
    );
  }

  function togglePublicService(name: string) {
    setSelectedPublicServices((current) =>
      current.includes(name) ? current.filter((entry) => entry !== name) : [...current, name],
    );
  }

  async function startImport() {
    if (!installationId || !repository || !branch) return;
    setBootstrapError(null);
    setIsPreparingRuntime(true);
    try {
      await ensureLocalKubernetesRuntime();
      const created = await confirm.mutateAsync({
        installationId,
        repository,
        branch,
        addons: selectedAddons,
        templateId,
        publicServices: selectedPublicServices,
      });
      setImportId(created.import_id);
    } catch (error) {
      setBootstrapError(
        error instanceof Error ? error.message : "Could not prepare the local Kubernetes runtime.",
      );
    } finally {
      setIsPreparingRuntime(false);
    }
  }

  const sourceTitle = templateId
    ? templates.data?.find((template) => template.id === templateId)?.name ?? "Starter template"
    : "Repository Compose";

  return (
    <>
      <Button variant="default" className={triggerClassName} onClick={() => setOpen(true)}>
        {triggerLabel}
      </Button>
      {open ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-surface-inset/80 p-4 sm:p-6">
          <section
            aria-modal="true"
            aria-label="Import from GitHub"
            role="dialog"
            className="w-full min-w-0 max-w-2xl rounded-lg border border-hairline-strong bg-surface-raised shadow-elev-3"
          >
            <div className="flex items-start justify-between gap-4 px-5 pb-0 pt-5 sm:px-7 sm:pt-7">
              <div>
                <p className="rd-serif-sm text-heading-lg text-ink">Import from GitHub</p>
                <p className="mt-1 max-w-xl text-caption text-ink-mute">
                  Review the exact Compose release before Rudder creates any infrastructure.
                </p>
              </div>
              <button
                className="grid h-7 w-7 shrink-0 place-items-center rounded-full text-ink-mute transition-colors duration-150 ease-out hover:bg-surface-soft hover:text-ink"
                onClick={() => {
                  reset();
                  setOpen(false);
                }}
                aria-label="Close"
              >
                <CloseIcon />
              </button>
            </div>

            {importId ? (
              <div className="px-5 pb-5 pt-6 sm:px-7 sm:pb-7">
                <div className="rounded-md border border-hairline bg-surface px-4 py-4">
                  <p className="text-caption text-ink">
                    Provisioning {imported.data?.repository ?? repository}.
                  </p>
                  <p className="mt-1 text-micro text-ink-mute">
                    Every service below shares one Compose release and its build log.
                  </p>
                  <ul className="mt-3">
                    {imported.data?.steps.map((step) => <Step key={step.service_id} step={step} />)}
                  </ul>
                  {imported.isError ? (
                    <p className="mt-3 text-caption text-status-failed">
                      Could not load import progress. Reopen the project to check the release.
                    </p>
                  ) : null}
                  {imported.data ? (
                    <button
                      className="rd-btn rd-btn-primary mt-4 h-9 px-lg"
                      onClick={() =>
                        router.push(
                          `/projects/${imported.data.project_id}/environments/${imported.data.environment_id}`,
                        )
                      }
                    >
                      Open imported project
                    </button>
                  ) : null}
                </div>
              </div>
            ) : (
              <>
                <StageMeter stage={stage} />
                <div className="min-h-[22rem] px-5 py-6 sm:px-7">
                  {status.isLoading ? (
                    <p className="text-caption text-ink-mute">Checking GitHub App setup…</p>
                  ) : null}
                  {status.isError ? (
                    <p className="text-caption text-status-failed">
                      Could not check GitHub App setup. Refresh and try again.
                    </p>
                  ) : null}
                  {status.data && !status.data.configured ? (
                    <div className="max-w-lg rounded-md border border-status-failed/30 bg-status-failed/5 px-4 py-4 text-caption text-ink-mute">
                      <p className="font-medium text-ink">GitHub import is not enabled here.</p>
                      <p className="mt-1">
                        A workspace operator must configure the Rudder GitHub App before repositories can be imported.
                      </p>
                    </div>
                  ) : null}

                  {status.data?.configured && stage === "source" ? (
                    <div>
                      <p className="text-micro text-ink-faint">Step 1 of 4</p>
                      <h2 className="mt-2 text-heading-md font-medium text-ink">Choose a source</h2>
                      <p className="mt-1 max-w-lg text-caption text-ink-mute">
                        Rudder always prefers a repository Compose file. Choose a reviewed starter only when the repository has no Compose definition.
                      </p>
                      <div className="mt-6 grid gap-px overflow-hidden rounded-md border border-hairline bg-hairline sm:grid-cols-2">
                        <button
                          type="button"
                          onClick={() => setTemplateId(null)}
                          className={[
                            "px-4 py-4 text-left transition-colors duration-150 ease-out",
                            templateId === null ? "bg-surface-raised shadow-[inset_0_0_0_1px_var(--rd-text-mute)]" : "bg-surface hover:bg-surface-soft",
                          ].join(" ")}
                        >
                          <span className="text-caption font-medium text-ink">Repository Compose</span>
                          <span className="mt-1 block text-micro text-ink-mute">
                            Use compose.yaml from the selected branch whenever it exists.
                          </span>
                        </button>
                        {(templates.data ?? []).map((template) => (
                          <button
                            key={template.id}
                            type="button"
                            onClick={() => setTemplateId(template.id)}
                            className={[
                              "px-4 py-4 text-left transition-colors duration-150 ease-out",
                              templateId === template.id ? "bg-surface-raised shadow-[inset_0_0_0_1px_var(--rd-text-mute)]" : "bg-surface hover:bg-surface-soft",
                            ].join(" ")}
                          >
                            <span className="text-caption font-medium text-ink">{template.name}</span>
                            <span className="mt-1 block text-micro text-ink-mute">{template.description}</span>
                          </button>
                        ))}
                      </div>
                      <div className="mt-6 flex justify-end">
                        <button
                          type="button"
                          onClick={() => setStage("repository")}
                          className="rd-btn rd-btn-primary h-9 px-lg"
                        >
                          Next: repository
                        </button>
                      </div>
                    </div>
                  ) : null}

                  {status.data?.configured && stage === "repository" ? (
                    <div>
                      <p className="text-micro text-ink-faint">Step 2 of 4</p>
                      <h2 className="mt-2 text-heading-md font-medium text-ink">Select repository</h2>
                      <p className="mt-1 max-w-lg text-caption text-ink-mute">
                        Choose the installation, repository, and branch whose manifest Rudder should inspect.
                      </p>
                      <div className="mt-6 space-y-4">
                        {installations.isLoading ? <p className="text-caption text-ink-mute">Finding your GitHub connection…</p> : null}
                        {installations.isError ? <p className="text-caption text-status-failed">Could not load GitHub connections.</p> : null}
                        {installations.data?.length === 0 ? (
                          <NoUsableInstallation installUrl={status.data.install_url} />
                        ) : null}
                        {(installations.data?.length ?? 0) > 0 ? (
                          <FormSelect
                            label="GitHub connection"
                            value={installationId ?? ""}
                            onChange={(value) => {
                              setInstallationId(Number(value) || null);
                              setRepository(null);
                              setBranch(null);
                            }}
                          >
                            {(installations.data ?? []).map((row) => (
                              <option key={row.id} value={row.id}>
                                {row.account_login} · {row.repository_selection === "all" ? "all repositories" : "selected repositories"}
                              </option>
                            ))}
                          </FormSelect>
                        ) : null}
                        {installationId ? (
                          <FormSelect
                            label="Repository"
                            value={repository ?? ""}
                            onChange={(value) => {
                              setRepository(value || null);
                              setBranch(null);
                            }}
                          >
                            <option value="">Choose a repository</option>
                            {(repositories.data ?? []).map((row) => (
                              <option key={row.full_name} value={row.full_name}>
                                {row.full_name}{row.private ? " · private" : ""}
                              </option>
                            ))}
                          </FormSelect>
                        ) : null}
                        {repositories.isLoading ? <p className="text-caption text-ink-mute">Loading repositories…</p> : null}
                        {repositories.isError ? <p className="text-caption text-status-failed">Could not load repositories for this connection.</p> : null}
                        {repository ? (
                          <FormSelect label="Branch" value={branch ?? ""} onChange={(value) => setBranch(value || null)}>
                            {(branches.data ?? []).map((value) => <option key={value} value={value}>{value}</option>)}
                          </FormSelect>
                        ) : null}
                      </div>
                      <div className="mt-6 flex items-center justify-between gap-3">
                        <button type="button" onClick={() => setStage("source")} className="rd-btn rd-btn-secondary h-9 px-lg">Back</button>
                        <button type="button" disabled={!canContinueRepository} onClick={() => setStage("services")} className="rd-btn rd-btn-primary h-9 px-lg">Next: review services</button>
                      </div>
                    </div>
                  ) : null}

                  {status.data?.configured && stage === "services" ? (
                    <div>
                      <p className="text-micro text-ink-faint">Step 3 of 4</p>
                      <h2 className="mt-2 text-heading-md font-medium text-ink">Review detected services</h2>
                      <p className="mt-1 max-w-lg text-caption text-ink-mute">Detection is evidence, not infrastructure. Confirm the roles and private dependencies before a release is created.</p>
                      {preview.isLoading ? <p className="mt-6 text-caption text-ink-mute">Inspecting the selected branch…</p> : null}
                      {preview.isError ? <p className="mt-6 text-caption text-status-failed">Could not inspect this repository. Check the branch and try again.</p> : null}
                      {preview.data ? (
                        <div className="mt-6 space-y-5">
                          <div className="rounded-md border border-hairline bg-surface px-4 py-4">
                            <p className="text-caption font-medium text-ink">{preview.data.compose_source === "repository" ? "Repository Compose detected" : "Generated Compose proposal"}</p>
                            <p className="mt-1 text-micro text-ink-mute">{preview.data.compose_source === "repository" ? "The repository manifest remains authoritative." : `${sourceTitle} supplies a reviewable starting point for this Node application.`}</p>
                          </div>
                          {preview.data.processes.length ? (
                            <div>
                              <p className="text-caption font-medium text-ink">Detected processes</p>
                              <ul className="mt-2 divide-y divide-hairline border-y border-hairline">
                                {preview.data.processes.map((process) => <li key={`${process.role}-${process.command}`} className="flex items-center justify-between gap-3 py-2 text-caption"><span className="text-ink">{process.role}</span><code className="truncate text-micro text-ink-mute">{process.command}</code></li>)}
                              </ul>
                            </div>
                          ) : null}
                          {preview.data.compose_source === "generated" ? (
                            <div>
                              <p className="text-caption font-medium text-ink">Private add-ons</p>
                              <div className="mt-2 space-y-2">
                                {preview.data.addons.map((addon) => <label key={addon} className="flex items-center gap-2 text-caption text-ink"><Checkbox checked={selectedAddons.includes(addon)} onChange={() => toggleAddon(addon)} />Provision private {addon}</label>)}
                                {preview.data.externally_managed.map((addon) => <p key={addon} className="text-micro text-ink-mute">{addon} already has an external connection and will not be provisioned.</p>)}
                              </div>
                            </div>
                          ) : null}
                        </div>
                      ) : null}
                      <div className="mt-6 flex items-center justify-between gap-3"><button type="button" onClick={() => setStage("repository")} className="rd-btn rd-btn-secondary h-9 px-lg">Back</button><button type="button" disabled={!preview.data} onClick={() => setStage("release")} className="rd-btn rd-btn-primary h-9 px-lg">Next: release summary</button></div>
                    </div>
                  ) : null}

                  {status.data?.configured && stage === "release" ? (
                    <div>
                      <p className="text-micro text-ink-faint">Step 4 of 4</p>
                      <h2 className="mt-2 text-heading-md font-medium text-ink">Confirm the release</h2>
                      <p className="mt-1 max-w-lg text-caption text-ink-mute">Only checked services receive a public URL. All others stay on Rudder&apos;s private network.</p>
                      {preview.data ? (
                        <div className="mt-6 space-y-5">
                          <div>
                            <p className="text-caption font-medium text-ink">Public URLs</p>
                            <ul className="mt-2 divide-y divide-hairline border-y border-hairline">
                              {preview.data.services.map((service) => <li key={service.name} className="flex items-center justify-between gap-3 py-2 text-caption"><div><p className="font-medium text-ink">{service.name}</p><p className="text-micro text-ink-mute">{service.role}{service.container_port ? ` · :${service.container_port}` : ""}</p></div>{service.is_public ? <label className="flex shrink-0 items-center gap-2 text-ink"><Checkbox checked={selectedPublicServices.includes(service.name)} onChange={() => togglePublicService(service.name)} />Public</label> : <span className="text-micro text-ink-faint">Private</span>}</li>)}
                            </ul>
                            {appServiceName && appComposeService ? (
                              <p className="mt-2 text-micro text-ink-mute" data-testid="import-naming-rule">
                                The public <code>{appComposeService}</code> service is created as the Rudder service <code>{appServiceName}</code>, named after the repository so its URL is unique. It keeps <code>{appComposeService}</code> as its private network name. Every other service keeps its Compose name.
                              </p>
                            ) : null}
                          </div>
                          <details className="rounded-md border border-hairline bg-surface px-3 py-2">
                            <summary className="cursor-pointer text-caption text-ink">View resolved Compose manifest</summary>
                            <pre className="mt-3 max-h-44 overflow-auto whitespace-pre-wrap break-words border-t border-hairline pt-3 font-mono text-micro leading-5 text-ink-mute">{preview.data.compose_manifest}</pre>
                          </details>
                        </div>
                      ) : <p className="mt-6 text-caption text-status-failed">The release preview is unavailable. Return to services and try again.</p>}
                      <div className="mt-6 flex items-center justify-between gap-3"><button type="button" onClick={() => setStage("services")} className="rd-btn rd-btn-secondary h-9 px-lg">Back</button><button type="button" disabled={!canConfirm} onClick={() => void startImport()} className="rd-btn rd-btn-primary h-9 px-lg">{isPreparingRuntime ? "Preparing local Kubernetes…" : confirm.isPending ? "Creating release…" : "Confirm and deploy"}</button></div>
                      {bootstrapError ? <p className="mt-3 text-caption text-status-failed">{bootstrapError}</p> : null}
                      {confirm.isError ? <p className="mt-3 text-caption text-status-failed">{confirm.error.message}</p> : null}
                    </div>
                  ) : null}
                </div>
              </>
            )}
          </section>
        </div>
      ) : null}
    </>
  );
}
