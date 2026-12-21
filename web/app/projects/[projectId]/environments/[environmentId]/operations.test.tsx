import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const hooks = vi.hoisted(() => {
  const mutation = { isPending: false, error: null, mutate: vi.fn() };
  return {
    operations: {
      isLoading: false,
      isError: false,
      data: {
        desired: {},
        observed: { reconciliation: { status: "healthy" } } as Record<string, unknown>,
        version: 1,
        pending_reconciliation: false,
        updated_at: "2026-07-28T00:00:00Z",
        capabilities: {
          database_engine: null as string | null,
          data_role: null as string | null,
          operations_available: true,
          rollback_available: true,
          job_commands_available: false,
          storage_expansion_available: false,
          backup_restore_available: false,
          backup_available: false,
          restore_available: false,
          read_replicas_available: false,
          unavailable_reasons: {} as Record<string, string>,
        },
        history: [
          {
            id: "operation-1",
            service_id: "service-1",
            kind: "scale",
            status: "healthy",
            requested: { replicas: 2 },
            observed: {},
            error_message: null,
            created_at: "2026-07-28T00:00:00Z",
            completed_at: "2026-07-28T00:00:01Z",
          },
        ],
        etag: '"1"',
      },
    },
    deployments: { data: [{ id: "old", service_id: "service-1", status: "superseded", image_tag: "registry/app:old", commit_sha: "old", error_message: null, created_at: "2026-07-27T00:00:00Z", became_live_at: "2026-07-27T00:00:01Z" }] },
    mutation,
    runtimeTarget: { data: undefined as { runtime: "docker" | "kubernetes" } | undefined },
  };
});

vi.mock("@/lib/queries", () => ({
  useServiceOperations: () => hooks.operations,
  useRuntimeTarget: () => hooks.runtimeTarget,
  useDeployments: () => hooks.deployments,
  useScaleOperation: () => hooks.mutation,
  useResourcesOperation: () => hooks.mutation,
  useAutoscalingOperation: () => hooks.mutation,
  usePlacementOperation: () => hooks.mutation,
  useRolloutOperation: () => hooks.mutation,
  useOperationRollback: () => hooks.mutation,
  useBackupOperation: () => hooks.mutation,
  useReadReplicasOperation: () => hooks.mutation,
  useStorageOperation: () => hooks.mutation,
  useScheduleOperation: () => hooks.mutation,
  useJobOperation: () => hooks.mutation,
  useObservabilityOperation: () => hooks.mutation,
  useDeleteScheduleOperation: () => hooks.mutation,
}));

import { Operations } from "./operations";

const app = {
  id: "service-1",
  environment_id: "environment-1",
  name: "api",
  kind: "app" as const,
  source_repo: "acme/api",
  source_branch: "main",
  dockerfile_path: null,
  build_config: {},
  start_command: null,
  container_port: 3000,
  health_check_path: "/health",
  health_check_port: null,
  cpu_limit: 1,
  memory_limit_mb: 512,
  replica_count: 1,
  canvas_x: 0,
  canvas_y: 0,
  created_at: "2026-07-28T00:00:00Z",
};

describe("Operations", () => {
  beforeEach(() => {
    hooks.mutation.mutate.mockClear();
    hooks.runtimeTarget.data = undefined;
    hooks.operations.data.observed = { reconciliation: { status: "healthy" } };
    hooks.operations.data.capabilities = {
      database_engine: null,
      data_role: null,
      operations_available: true,
      rollback_available: true,
      job_commands_available: false,
      storage_expansion_available: false,
      backup_restore_available: false,
      backup_available: false,
      restore_available: false,
      read_replicas_available: false,
      unavailable_reasons: {},
    };
  });

  it("exposes workload controls and labels immutable restore as no-build", () => {
    render(<Operations service={app} />);

    expect(screen.getByRole("heading", { name: "Run" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply scale" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Restore" })).toBeTruthy();
    expect(screen.getByText(/No source build is started/)).toBeTruthy();
    expect(screen.getByText("scale")).toBeTruthy();
  });

  it("submits a manually requested replica count", async () => {
    const user = userEvent.setup();
    render(<Operations service={app} />);

    const field = screen.getByRole("textbox", { name: "Manual replicas" });
    await user.clear(field);
    await user.type(field, "3");
    await user.click(screen.getByRole("button", { name: "Apply scale" }));

    expect(hooks.mutation.mutate).toHaveBeenCalledWith(3);
  });

  it("submits a manual disruption budget for an HA application", async () => {
    const user = userEvent.setup();
    render(<Operations service={app} />);

    const field = screen.getByRole("textbox", { name: "Maximum unavailable during maintenance" });
    await user.type(field, "1");
    await user.click(screen.getByRole("button", { name: "Apply placement" }));

    expect(hooks.mutation.mutate).toHaveBeenCalledWith({
      node_selector: {},
      topology_spread: false,
      anti_affinity: false,
      max_unavailable: 1,
    });
  });

  it("requires confirmation before restoring an immutable deployment", async () => {
    const user = userEvent.setup();
    render(<Operations service={app} />);

    await user.click(screen.getByRole("button", { name: "Restore" }));

    expect(hooks.mutation.mutate).not.toHaveBeenCalled();
    expect(
      screen.getByRole("button", { name: "Confirm restore without a build" }),
    ).toBeTruthy();

    await user.click(
      screen.getByRole("button", { name: "Confirm restore without a build" }),
    );

    expect(hooks.mutation.mutate).toHaveBeenCalledWith("old");
  });

  it("never lists the live release or a pruned release as a restore target", () => {
    const original = hooks.deployments.data;
    const release = { service_id: "service-1", image_tag: "registry/app:x", error_message: null, created_at: "2026-07-27T00:00:00Z", became_live_at: "2026-07-27T00:00:01Z" };
    hooks.deployments.data = [
      { ...release, id: "live", status: "live", commit_sha: "1111111aaaa", reason: "operations" },
      { ...release, id: "previous", status: "superseded", commit_sha: "2222222bbbb", reason: "operations" },
      { ...release, id: "pruned", status: "superseded", commit_sha: "3333333cccc", pruned_at: "2026-07-28T00:00:00Z" },
    ] as unknown as typeof hooks.deployments.data;
    try {
      render(<Operations service={app} />);

      expect(screen.getAllByRole("button", { name: "Restore" })).toHaveLength(1);
      expect(screen.getByText("2222222")).toBeTruthy();
      expect(screen.getByText("operations")).toBeTruthy();
      expect(screen.queryByText(/^1111111/)).toBeNull();
      expect(screen.queryByText(/^3333333/)).toBeNull();
    } finally {
      hooks.deployments.data = original;
    }
  });

  it("says why there is nothing to restore when only the live and pruned releases exist", () => {
    const original = hooks.deployments.data;
    const release = { service_id: "service-1", image_tag: "registry/app:x", error_message: null, created_at: "2026-07-27T00:00:00Z", became_live_at: "2026-07-27T00:00:01Z" };
    hooks.deployments.data = [
      { ...release, id: "live", status: "live", commit_sha: "1111111aaaa" },
      { ...release, id: "pruned", status: "superseded", commit_sha: "3333333cccc", pruned_at: "2026-07-28T00:00:00Z" },
    ] as unknown as typeof hooks.deployments.data;
    try {
      render(<Operations service={app} />);

      expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
      expect(screen.getByText(/No earlier release to restore\. The live release is already serving, and pruned releases cannot be restored/)).toBeTruthy();
    } finally {
      hooks.deployments.data = original;
    }
  });

  it("does not expose database write controls for an application", () => {
    render(<Operations service={app} />);
    expect(screen.getByText("Data controls are unavailable until Rudder confirms managed database capability for this service.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Create backup" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Run job" })).toBeNull();
    expect(screen.getByText("No approved one-off or scheduled commands are configured for this service.")).toBeTruthy();
  });

  it("only exposes SQL data controls after the server reports a managed engine", () => {
    hooks.operations.data.capabilities = {
      database_engine: "postgres",
      data_role: "primary",
      operations_available: true,
      rollback_available: false,
      unavailable_reasons: {},
      job_commands_available: false,
      storage_expansion_available: false,
      backup_restore_available: false,
      backup_available: false,
      restore_available: false,
      read_replicas_available: false,
    };
    render(<Operations service={{ ...app, kind: "database" }} />);

    expect(screen.queryByRole("button", { name: "Create backup" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Request replicas" })).toBeNull();
    expect(
      screen.getByText("Data operations are not available for this managed service."),
    ).toBeTruthy();
  });

  it("only exposes data actions confirmed by the server", () => {
    hooks.operations.data.capabilities = {
      database_engine: "postgres",
      data_role: "primary",
      operations_available: true,
      rollback_available: false,
      unavailable_reasons: {},
      job_commands_available: false,
      storage_expansion_available: true,
      backup_restore_available: true,
      backup_available: true,
      restore_available: false,
      read_replicas_available: true,
    };
    render(<Operations service={{ ...app, kind: "database" }} />);

    expect(screen.getByRole("button", { name: "Create backup" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Request replicas" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Request storage expansion" })).toBeTruthy();
    expect(screen.getByText(/Database restore is not available in Rudder/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "see the restore drill" })).toBeTruthy();
  });

  it("never offers a database restore action, because the API refuses one", () => {
    hooks.operations.data.capabilities = {
      database_engine: "postgres",
      data_role: "primary",
      operations_available: true,
      rollback_available: false,
      unavailable_reasons: {},
      job_commands_available: false,
      storage_expansion_available: true,
      backup_restore_available: false,
      backup_available: true,
      restore_available: false,
      read_replicas_available: true,
    };
    render(<Operations service={{ ...app, kind: "database" }} />);

    expect(screen.queryByRole("button", { name: /restore/i })).toBeNull();
    expect(screen.getByText(/recovering one into a new cluster/)).toBeTruthy();
  });

  it("disables every control the runtime would not apply and says why", () => {
    const reason =
      "The Docker runtime does not apply service operations; only restoring an immutable release takes effect there.";
    hooks.operations.data.capabilities = {
      ...hooks.operations.data.capabilities,
      operations_available: false,
      unavailable_reasons: { operations: reason, jobs: reason },
    };
    render(<Operations service={app} />);

    expect(screen.getByRole("note").textContent).toBe(reason);
    for (const name of ["Apply scale", "Save resources", "Apply autoscaling", "Save rollout", "Apply placement", "Save observability"]) {
      // Disabled through the surrounding <fieldset disabled>.
      expect(screen.getByRole("button", { name }).matches(":disabled")).toBe(true);
    }
    // Restoring a release still works on Docker.
    expect((screen.getByRole("button", { name: "Restore" }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.getAllByText(reason)).toHaveLength(2);
  });

  it("disables release restore with the reason when the runtime cannot move traffic", () => {
    const reason = "The Kubernetes runtime applies service operations only to services from a GitHub import.";
    hooks.operations.data.capabilities = {
      ...hooks.operations.data.capabilities,
      operations_available: false,
      rollback_available: false,
      unavailable_reasons: { operations: reason, rollback: reason },
    };
    render(<Operations service={app} />);

    expect((screen.getByRole("button", { name: "Restore" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getAllByText(reason).length).toBeGreaterThanOrEqual(2);
  });

  it("hides backup for a service outside an import and shows the server's reason", () => {
    const reason =
      "The Kubernetes runtime applies service operations only to services from a GitHub import, and this service was not imported.";
    hooks.operations.data.capabilities = {
      database_engine: "postgres",
      data_role: "primary",
      operations_available: false,
      rollback_available: false,
      job_commands_available: false,
      storage_expansion_available: false,
      backup_restore_available: false,
      backup_available: false,
      restore_available: false,
      read_replicas_available: false,
      unavailable_reasons: {
        operations: reason,
        backup: reason,
        read_replicas: reason,
        storage_expansion: reason,
      },
    };
    render(<Operations service={{ ...app, kind: "database" }} />);

    expect(screen.queryByRole("button", { name: "Create backup" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Request replicas" })).toBeNull();
    // Said once at the top and once, deduplicated, in the Data section.
    expect(screen.getAllByText(reason)).toHaveLength(2);
  });

  it("is honest that blue/green and canary need a traffic manager", async () => {
    const user = userEvent.setup();
    hooks.operations.data.observed = {
      reconciliation: { status: "healthy" },
      rollout: { status: "degraded", reason: "canary rollout requires a traffic manager and is not enabled for this cluster" },
    };
    render(<Operations service={app} />);

    expect(screen.getByText("canary rollout requires a traffic manager and is not enabled for this cluster")).toBeTruthy();
    await user.selectOptions(screen.getByRole("combobox", { name: "Rollout strategy" }), "canary");
    expect(screen.getByText(/Rudder applies only rolling updates today/)).toBeTruthy();
    expect(screen.getByText(/does not deploy or manage Grafana/)).toBeTruthy();
  });
});
