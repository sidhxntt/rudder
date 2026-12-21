"use client";

import { useRouter } from "next/navigation";
import { useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import { CloseIcon } from "@/components/ui/close-icon";
import { Input } from "@/components/ui/input";
import { errorText } from "@/lib/api";
import { useCreateProject } from "@/lib/queries";

/** The control plane's ProjectName rule: trimmed, 1-64 characters. */
export const PROJECT_NAME_MAX = 64;

/**
 * Create an empty project without a repository — the web equivalent of
 * `rudder project create NAME` (`POST /projects`). The control plane creates
 * its `production` environment in the same transaction; services are added on
 * the environment canvas afterwards.
 */
export function CreateProjectDialog({
  triggerLabel = "New project",
  triggerVariant = "outline",
}: {
  triggerLabel?: string;
  triggerVariant?: "default" | "outline";
}) {
  const router = useRouter();
  const create = useCreateProject();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const trimmed = name.trim();
  const tooLong = trimmed.length > PROJECT_NAME_MAX;

  function close() {
    setOpen(false);
    setName("");
    create.reset();
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!trimmed || tooLong) return;
    const project = await create.mutateAsync(trimmed).catch(() => null); // shown from create.error
    if (!project) return;
    close();
    router.push(`/projects/${project.id}`);
  }

  return (
    <>
      <Button variant={triggerVariant} size="sm" onClick={() => setOpen(true)}>
        {triggerLabel}
      </Button>
      {open ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-surface-inset/80 p-4 sm:p-6">
          <section
            aria-modal="true"
            aria-labelledby="create-project-title"
            role="dialog"
            className="w-full min-w-0 max-w-md rounded-lg border border-hairline-strong bg-surface-raised shadow-elev-3"
          >
            <form onSubmit={(event) => void submit(event)}>
              <div className="flex items-start justify-between gap-md px-xl pt-xl">
                <div>
                  <h2 id="create-project-title" className="rd-serif-sm text-heading-lg text-ink">New project</h2>
                  <p className="mt-xxs text-caption text-ink-mute">
                    An empty project with a production environment. Add services on its canvas, or use
                    Import from GitHub to start from a repository.
                  </p>
                </div>
                <button
                  type="button"
                  className="grid h-7 w-7 shrink-0 place-items-center rounded-full text-ink-mute transition-colors duration-150 ease-out hover:bg-surface-soft hover:text-ink"
                  onClick={close}
                  aria-label="Close"
                >
                  <CloseIcon />
                </button>
              </div>
              <label className="mt-lg block px-xl">
                <span className="text-micro text-ink-secondary">Project name</span>
                <Input
                  autoFocus
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  aria-label="Project name"
                  placeholder="checkout"
                  className="mt-xs"
                />
              </label>
              {tooLong ? (
                <p className="px-xl pt-xs text-micro text-status-failed">
                  Use at most {PROJECT_NAME_MAX} characters.
                </p>
              ) : null}
              {create.isError ? (
                <p role="alert" className="px-xl pt-xs text-micro text-status-failed">
                  {errorText(create.error)}
                </p>
              ) : null}
              <div className="mt-lg flex justify-end gap-sm border-t border-hairline px-xl py-md">
                <Button type="button" variant="ghost" size="sm" onClick={close}>
                  Cancel
                </Button>
                <Button type="submit" size="sm" disabled={!trimmed || tooLong || create.isPending}>
                  {create.isPending ? "Creating…" : "Create project"}
                </Button>
              </div>
            </form>
          </section>
        </div>
      ) : null}
    </>
  );
}
