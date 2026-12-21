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
          job_commands_available: false,
          storage_expansion_available: false,
          backup_restore_available: false,
          backup_available: false,
          restore_available: false,
          read_replicas_available: false,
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
      job_commands_available: false,
      storage_expansion_available: false,
      backup_restore_available: false,
      backup_available: false,
      restore_available: false,
      read_replicas_available: false,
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

  it("says that the Docker runtime records but does not apply Kubernetes operations", () => {
    hooks.runtimeTarget.data = { runtime: "docker" };
    render(<Operations service={app} />);

    expect(screen.getByText(/only a\s+Kubernetes runtime applies them/)).toBeTruthy();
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
