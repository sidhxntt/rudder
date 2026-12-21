"use client";

import { useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { errorText } from "@/lib/api";
import { useAddService, useRuntimeTarget } from "@/lib/queries";
import type { DatabaseTemplate, RuntimeTarget, Service, ServiceCreate } from "@/lib/types";

/**
 * D9 — the control plane's resource-name rule (`services/naming.py`): a
 * lowercase DNS label, 1-32 characters, starting and ending alphanumeric.
 * Checked here only to say so before the round trip; the server enforces it.
 */
export const NAME_PATTERN = /^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$/;
const REPOSITORY_PATTERN = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;

export type AddServiceSource = "repository" | "image" | "database";

export type AddServiceForm = {
  source: AddServiceSource;
  name: string;
  repository: string;
  branch: string;
  image: string;
  port: string;
  template: DatabaseTemplate;
};

export type AddServiceRequest =
  | { kind: "service"; body: ServiceCreate }
  | { kind: "database"; template: DatabaseTemplate };

const SOURCES: readonly { id: AddServiceSource; label: string; detail: string }[] = [
  { id: "repository", label: "Repository", detail: "Build a GitHub repository with its Dockerfile." },
  { id: "image", label: "Docker image", detail: "Run a published image. Nothing is built." },
  { id: "database", label: "Database", detail: "A reviewed Postgres, Redis or MySQL service." },
];

const TEMPLATES: readonly { id: DatabaseTemplate; label: string }[] = [
  { id: "postgres", label: "PostgreSQL" },
  { id: "redis", label: "Redis" },
  { id: "mysql", label: "MySQL" },
];

/**
 * Turn the form into exactly one API request, or the first reason it cannot
 * be sent. The three requests are the CLI's own:
 * `rudder service create NAME --repo R --branch B --port P`,
 * `rudder service create --data '{"build_config":{"managed_image":…}}'`, and
 * `rudder service template postgres|redis|mysql`.
 */
export function addServiceRequest(
  form: AddServiceForm,
): { ok: true; request: AddServiceRequest } | { ok: false; error: string } {
  if (form.source === "database") return { ok: true, request: { kind: "database", template: form.template } };

  const name = form.name.trim();
  if (!NAME_PATTERN.test(name)) {
    return {
      ok: false,
      error: "Name must be a lowercase DNS label: a-z, 0-9 and hyphens, 1-32 characters, starting and ending with a letter or digit.",
    };
  }
  const port = Number(form.port);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return { ok: false, error: "Port must be an integer from 1 to 65535." };
  }

  if (form.source === "repository") {
    const repository = form.repository.trim();
    if (!REPOSITORY_PATTERN.test(repository)) return { ok: false, error: "Repository must be owner/repo." };
    return {
      ok: true,
      request: {
        kind: "service",
        body: { name, source_repo: repository, source_branch: form.branch.trim() || "main", container_port: port },
      },
    };
  }

  const image = form.image.trim();
  if (!image || /\s/.test(image)) return { ok: false, error: "Image must be a reference such as nginx:1.27-alpine." };
  return {
    ok: true,
    request: { kind: "service", body: { name, source_repo: null, container_port: port, build_config: { managed_image: image } } },
  };
}

/**
 * On the Kubernetes runtime a service added here is released on its own in the
 * environment's namespace, with the same quota, network policy and public
 * route rules as an imported graph. Say where it will run, and, on a managed
 * cluster, that a Docker image must be an immutable registry digest.
 */
export function KubernetesRuntimeNotice({ runtime }: { runtime: RuntimeTarget | undefined }) {
  if (runtime?.runtime !== "kubernetes") return null;
  return (
    <section
      aria-label="Kubernetes runtime notice"
      className="border-b border-hairline bg-surface-inset px-lg py-md"
    >
      <p className="text-micro font-medium text-ink">
        Deploys to {runtime.label} in this environment&apos;s namespace
      </p>
      <p className="pt-xxs text-micro text-ink-secondary">
        The service runs under the environment&apos;s quota and private network policy. An
        application gets a public route at its system domain; a database stays private. Services in
        this environment reach each other by name, for example postgres or redis.
        {runtime.target === "kind"
          ? null
          : " On this managed cluster a Docker image must be an immutable digest from its registry; catalog databases are exempt."}
      </p>
    </section>
  );
}

/** Add one service to this environment, the way `rudder service create|template` does. */
export function AddServicePanel({
  environmentId,
  onCreated,
}: {
  environmentId: string;
  onCreated: (service: Service) => void;
}) {
  const runtime = useRuntimeTarget();
  const add = useAddService(environmentId);
  const [form, setForm] = useState<AddServiceForm>({
    source: "repository",
    name: "",
    repository: "",
    branch: "main",
    image: "",
    port: "8080",
    template: "postgres",
  });
  const [invalid, setInvalid] = useState<string | null>(null);

  function update(patch: Partial<AddServiceForm>) {
    setForm((current) => ({ ...current, ...patch }));
    setInvalid(null);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    const result = addServiceRequest(form);
    if (!result.ok) {
      setInvalid(result.error);
      return;
    }
    const service = await add.mutateAsync(result.request).catch(() => null); // shown from add.error
    if (service) onCreated(service);
  }

  return (
    <div className="rd-scroll min-h-0 flex-1 overflow-auto">
      <KubernetesRuntimeNotice runtime={runtime.data} />
      <form onSubmit={(event) => void submit(event)} className="px-lg py-lg">
        <fieldset>
          <legend className="text-caption font-medium text-ink">Source</legend>
          <div role="radiogroup" aria-label="Service source" className="mt-sm grid gap-xs">
            {SOURCES.map((source) => (
              <button
                key={source.id}
                type="button"
                role="radio"
                aria-checked={form.source === source.id}
                onClick={() => update({ source: source.id })}
                className={[
                  "rounded-sm border px-md py-sm text-left outline-none transition-colors focus-visible:border-accent",
                  form.source === source.id
                    ? "border-accent bg-surface-raised"
                    : "border-hairline hover:border-hairline-strong",
                ].join(" ")}
              >
                <span className="block text-caption text-ink">{source.label}</span>
                <span className="block pt-xxs text-micro text-ink-mute">{source.detail}</span>
              </button>
            ))}
          </div>
        </fieldset>

        {form.source === "database" ? (
          <fieldset className="mt-lg">
            <legend className="text-micro text-ink-secondary">Template</legend>
            <div role="radiogroup" aria-label="Database template" className="mt-xs flex gap-xs">
              {TEMPLATES.map((template) => (
                <Button
                  key={template.id}
                  role="radio"
                  aria-checked={form.template === template.id}
                  variant={form.template === template.id ? "default" : "outline"}
                  size="sm"
                  onClick={() => update({ template: template.id })}
                >
                  {template.label}
                </Button>
              ))}
            </div>
            <p className="pt-sm text-micro text-ink-mute">
              Creates a private service named <span className="font-mono text-ink">{form.template}</span> with
              generated credentials and a volume. It has no public URL. Adding it twice returns the existing one.
            </p>
          </fieldset>
        ) : (
          <div className="mt-lg grid gap-md">
            <label className="block">
              <span className="text-micro text-ink-secondary">Name</span>
              <Input
                value={form.name}
                onChange={(event) => update({ name: event.target.value })}
                aria-label="Service name"
                placeholder="web"
                className="mt-xs"
              />
              <span className="block pt-xxs text-micro text-ink-faint">
                Lowercase DNS label. It becomes part of the service&apos;s URL.
              </span>
            </label>
            {form.source === "repository" ? (
              <>
                <label className="block">
                  <span className="text-micro text-ink-secondary">Repository</span>
                  <Input
                    value={form.repository}
                    onChange={(event) => update({ repository: event.target.value })}
                    aria-label="Repository"
                    placeholder="owner/repo"
                    className="mt-xs"
                  />
                </label>
                <label className="block">
                  <span className="text-micro text-ink-secondary">Branch</span>
                  <Input
                    value={form.branch}
                    onChange={(event) => update({ branch: event.target.value })}
                    aria-label="Branch"
                    className="mt-xs"
                  />
                </label>
              </>
            ) : (
              <label className="block">
                <span className="text-micro text-ink-secondary">Image</span>
                <Input
                  value={form.image}
                  onChange={(event) => update({ image: event.target.value })}
                  aria-label="Image"
                  placeholder="nginx:1.27-alpine"
                  className="mt-xs"
                />
              </label>
            )}
            <label className="block">
              <span className="text-micro text-ink-secondary">Port</span>
              <Input
                value={form.port}
                onChange={(event) => update({ port: event.target.value })}
                aria-label="Port"
                inputMode="numeric"
                className="mt-xs w-28"
              />
              <span className="block pt-xxs text-micro text-ink-faint">The port the container listens on.</span>
            </label>
          </div>
        )}

        {invalid ? <p role="alert" className="pt-md text-micro text-status-failed">{invalid}</p> : null}
        {add.isError ? (
          <p role="alert" className="pt-md text-micro text-status-failed">{errorText(add.error)}</p>
        ) : null}

        <div className="mt-lg flex items-center justify-between gap-md border-t border-hairline pt-md">
          <p className="text-micro text-ink-faint">Adding a service does not deploy it.</p>
          <Button type="submit" size="sm" disabled={add.isPending}>
            {add.isPending ? "Adding…" : "Add service"}
          </Button>
        </div>
      </form>
    </div>
  );
}
