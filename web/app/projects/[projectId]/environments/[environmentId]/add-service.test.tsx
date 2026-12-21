import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api";
import type { RuntimeTarget } from "@/lib/types";

const { mutation, runtime } = vi.hoisted(() => ({
  mutation: {
    mutateAsync: vi.fn(),
    isPending: false,
    isError: false,
    error: null as unknown,
  },
  runtime: { data: undefined as RuntimeTarget | undefined },
}));

vi.mock("@/lib/queries", () => ({
  useAddService: () => mutation,
  useRuntimeTarget: () => runtime,
}));

import { AddServicePanel, addServiceRequest, type AddServiceForm } from "./add-service";
import { DeployRequestError } from "./detail-panel";

const KIND: RuntimeTarget = {
  runtime: "kubernetes",
  target: "kind",
  label: "Kind",
  status: "verified",
  status_label: "Verified locally",
};

function form(overrides: Partial<AddServiceForm>): AddServiceForm {
  return {
    source: "repository",
    name: "web",
    repository: "acme/web",
    branch: "main",
    image: "",
    port: "8080",
    template: "postgres",
    ...overrides,
  };
}

beforeEach(() => {
  mutation.mutateAsync.mockReset();
  mutation.isError = false;
  mutation.error = null;
  runtime.data = undefined;
});

describe("add-service requests", () => {
  it("sends a repository service exactly as rudder service create does", () => {
    expect(addServiceRequest(form({ branch: " " }))).toEqual({
      ok: true,
      request: {
        kind: "service",
        body: { name: "web", source_repo: "acme/web", source_branch: "main", container_port: 8080 },
      },
    });
  });

  it("sends a Docker image service as a managed image with no repository", () => {
    expect(addServiceRequest(form({ source: "image", name: "proxy", image: "nginx:1.27-alpine", port: "80" }))).toEqual({
      ok: true,
      request: {
        kind: "service",
        body: { name: "proxy", source_repo: null, container_port: 80, build_config: { managed_image: "nginx:1.27-alpine" } },
      },
    });
  });

  it("uses the reviewed catalog for a database", () => {
    expect(addServiceRequest(form({ source: "database", template: "redis", name: "" }))).toEqual({
      ok: true,
      request: { kind: "database", template: "redis" },
    });
  });

  it("refuses names, repositories and ports the control plane would reject", () => {
    expect(addServiceRequest(form({ name: "Web_App" })).ok).toBe(false);
    expect(addServiceRequest(form({ repository: "not-a-repo" })).ok).toBe(false);
    expect(addServiceRequest(form({ port: "70000" })).ok).toBe(false);
    expect(addServiceRequest(form({ source: "image", image: "" })).ok).toBe(false);
  });
});

it("adds a database template and hands back the new service", async () => {
  const created = { id: "service-pg", name: "postgres" };
  mutation.mutateAsync.mockResolvedValue(created);
  const onCreated = vi.fn();
  const user = userEvent.setup();
  render(<AddServicePanel environmentId="env" onCreated={onCreated} />);

  await user.click(screen.getByRole("radio", { name: /Database/ }));
  await user.click(screen.getByRole("radio", { name: "MySQL" }));
  await user.click(screen.getByRole("button", { name: "Add service" }));

  expect(mutation.mutateAsync).toHaveBeenCalledWith({ kind: "database", template: "mysql" });
  expect(onCreated).toHaveBeenCalledWith(created);
});

it("says where a service added on the Kubernetes runtime will run", () => {
  runtime.data = KIND;
  render(<AddServicePanel environmentId="env" onCreated={vi.fn()} />);

  const notice = screen.getByRole("region", { name: "Kubernetes runtime notice" });
  expect(notice.textContent).toContain("Deploys to Kind in this environment's namespace");
  expect(notice.textContent).toContain("reach each other by name");
  expect(notice.textContent).not.toContain("refused");
  expect(notice.textContent).not.toContain("immutable digest");
});

it("tells a managed-cluster operator that images must be immutable digests", () => {
  runtime.data = { ...KIND, target: "gke", label: "GKE", status: "not_verified", status_label: "Not verified" };
  render(<AddServicePanel environmentId="env" onCreated={vi.fn()} />);

  const notice = screen.getByRole("region", { name: "Kubernetes runtime notice" });
  expect(notice.textContent).toContain("immutable digest");
});

it("shows no Kubernetes notice on the Docker runtime", () => {
  runtime.data = { ...KIND, runtime: "docker", target: "docker", label: "Local Docker" };
  render(<AddServicePanel environmentId="env" onCreated={vi.fn()} />);

  expect(screen.queryByRole("region", { name: "Kubernetes runtime notice" })).toBeNull();
});

it("shows the control plane's validation message for a refused create", () => {
  mutation.isError = true;
  mutation.error = new ApiError(422, "validation_error", "request validation failed", {
    errors: [{ loc: ["body", "name"], msg: "String should match pattern" }],
  });
  render(<AddServicePanel environmentId="env" onCreated={vi.fn()} />);

  expect(screen.getByRole("alert").textContent).toBe("name: String should match pattern");
});

describe("deploy refusals", () => {
  it("explains a Kubernetes release refusal instead of a generic failure", () => {
    const message =
      "A GitHub-imported service in this environment already uses the Kubernetes name 'worker'.";
    const refusal = new ApiError(422, "kubernetes_service_name_conflict", message, {
      runtime: "kubernetes",
    });
    render(<DeployRequestError error={refusal} />);

    expect(screen.getByText("Not deployable on the Kubernetes runtime")).toBeTruthy();
    expect(screen.getByText(message)).toBeTruthy();
  });

  it("names any other refusal's reason", () => {
    render(<DeployRequestError error={new ApiError(409, "conflict", "A deploy is already in flight.")} />);

    expect(screen.getByRole("alert").textContent).toBe("Deploy request failed: A deploy is already in flight.");
  });
});
