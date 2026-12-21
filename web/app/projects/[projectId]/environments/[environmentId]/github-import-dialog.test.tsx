import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const hooks = vi.hoisted(() => ({
  confirm: { isPending: false, isError: false, mutateAsync: vi.fn() },
  status: { data: { configured: true, install_url: null }, isLoading: false, isError: false },
  templates: { data: [{ id: "node-web", name: "Node web service", description: "A web app", addons: [] }] },
  installations: {
    data: [{ id: 7, account_login: "acme", repository_selection: "all" }],
    isLoading: false,
    isError: false,
  },
  repositories: {
    data: [{ full_name: "acme/api", default_branch: "main", private: true }],
    isLoading: false,
    isError: false,
  },
  branches: { data: ["main"] },
  imported: { data: undefined, isError: false },
  preview: {
    data: {
      is_node_app: true,
      addons: ["postgres"],
      externally_managed: [],
      compose_source: "generated" as const,
      compose_manifest: "services:\n  app: {}\n  postgres: {}\n  grafana: {}",
      services: [
        { name: "app", role: "web", public_port: 3000, container_port: 3000, is_public: true },
        { name: "postgres", role: "database", public_port: null, container_port: 5432, is_public: false },
        { name: "grafana", role: "observability", public_port: 3000, container_port: 3000, is_public: true },
      ],
      processes: [{ role: "worker" as const, command: "npm run worker", source: "package_json" as const }],
      app_service_name: "api",
    },
    isLoading: false,
    isError: false,
  },
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/queries", () => ({
  useConfirmGitHubImport: () => hooks.confirm,
  useGitHubBranches: () => hooks.branches,
  useGitHubImport: () => hooks.imported,
  useGitHubImportPreview: () => hooks.preview,
  useGitHubImportStatus: () => hooks.status,
  useGitHubImportTemplates: () => hooks.templates,
  useGitHubInstallations: () => hooks.installations,
  useGitHubRepositories: () => hooks.repositories,
}));

import { GitHubImportDialog } from "./github-import-dialog";

describe("GitHubImportDialog", () => {
  beforeEach(() => {
    hooks.confirm.mutateAsync.mockReset();
    hooks.confirm.mutateAsync.mockResolvedValue({ import_id: "import-1" });
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ status: "ready" }),
      }),
    );
  });

  it("guides a repository import through source, repository, review, and release confirmation", async () => {
    const user = userEvent.setup();
    render(<GitHubImportDialog />);

    await user.click(screen.getByRole("button", { name: "Import from GitHub" }));
    expect(screen.getByText("Step 1 of 4")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Choose a source" })).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Next: repository" }));
    expect(screen.getByText("Step 2 of 4")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Select repository" })).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Next: review services" }));
    expect(screen.getByText("Step 3 of 4")).toBeTruthy();
    expect(screen.getByText("Detected processes")).toBeTruthy();
    expect(screen.getByText("npm run worker")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Next: release summary" }));
    const publicServiceChecks = screen.getAllByRole("checkbox", { name: "Public" });
    expect((publicServiceChecks[0] as HTMLInputElement).checked).toBe(true);
    expect((publicServiceChecks[1] as HTMLInputElement).checked).toBe(false);
    await user.click(publicServiceChecks[1]);

    expect(screen.getByText("Step 4 of 4")).toBeTruthy();
    expect(screen.getByText("Public URLs")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Confirm and deploy" }).hasAttribute("disabled")).toBe(false);
    // The naming rule is stated before anything is created.
    expect(screen.getByTestId("import-naming-rule").textContent).toBe(
      "The public app service is created as the Rudder service api, named after the repository so its URL is unique. It keeps app as its private network name. Every other service keeps its Compose name.",
    );
  });

  it("ensures the local Kubernetes runtime before creating the first release", async () => {
    const user = userEvent.setup();
    render(<GitHubImportDialog />);

    await user.click(screen.getByRole("button", { name: "Import from GitHub" }));
    await user.click(screen.getByRole("button", { name: "Next: repository" }));
    await user.click(screen.getByRole("button", { name: "Next: review services" }));
    await user.click(screen.getByRole("button", { name: "Next: release summary" }));
    await user.click(screen.getByRole("button", { name: "Confirm and deploy" }));

    await waitFor(() => {
      expect(fetch).toHaveBeenCalledWith("/api/local-kubernetes/bootstrap", {
        method: "POST",
      });
    });
    await waitFor(() => expect(hooks.confirm.mutateAsync).toHaveBeenCalledOnce());
  });

  it("shows local Kubernetes preparation before the release request starts", async () => {
    const user = userEvent.setup();
    let resolveBootstrap: ((response: { ok: boolean; json: () => Promise<{ status: string }> }) => void) | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise((resolve) => {
            resolveBootstrap = resolve;
          }),
      ),
    );
    render(<GitHubImportDialog />);

    await user.click(screen.getByRole("button", { name: "Import from GitHub" }));
    await user.click(screen.getByRole("button", { name: "Next: repository" }));
    await user.click(screen.getByRole("button", { name: "Next: review services" }));
    await user.click(screen.getByRole("button", { name: "Next: release summary" }));
    await user.click(screen.getByRole("button", { name: "Confirm and deploy" }));

    expect(await screen.findByRole("button", { name: "Preparing local Kubernetes…" })).toBeTruthy();
    expect(hooks.confirm.mutateAsync).not.toHaveBeenCalled();

    resolveBootstrap?.({ ok: true, json: async () => ({ status: "ready" }) });
    await waitFor(() => expect(hooks.confirm.mutateAsync).toHaveBeenCalledOnce());
  });

  it("explains the organization rule instead of looping back to GitHub when no installation is usable", async () => {
    const user = userEvent.setup();
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    const savedStatus = hooks.status.data;
    const savedInstallations = hooks.installations.data;
    (hooks.status as { data: { configured: boolean; install_url: string | null } }).data = {
      configured: true,
      install_url: "https://github.com/apps/rudder/installations/new",
    };
    hooks.installations.data = [];
    try {
      render(<GitHubImportDialog />);
      await user.click(screen.getByRole("button", { name: "Import from GitHub" }));
      await user.click(screen.getByRole("button", { name: "Next: repository" }));

      expect(screen.getByText("No GitHub connection you can use yet")).toBeTruthy();
      expect(
        screen.getByText(/Installations on organizations can only be used by the Rudder admin/),
      ).toBeTruthy();
      const link = screen.getByRole("link", { name: "Install the GitHub App" });
      expect(link.getAttribute("href")).toBe("https://github.com/apps/rudder/installations/new");
      expect(assign).not.toHaveBeenCalled();
    } finally {
      hooks.status.data = savedStatus;
      hooks.installations.data = savedInstallations;
      vi.unstubAllGlobals();
    }
  });
});
