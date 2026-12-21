import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";

import { DeployHistory } from "./deploy-history";

it("offers restore only for an earlier successful immutable release", async () => {
  const onRollback = vi.fn();
  const user = userEvent.setup();

  render(
    <DeployHistory
      selectedId="live"
      onSelect={vi.fn()}
      onRollback={onRollback}
      deployments={[
        {
          id: "live",
          service_id: "service",
          status: "live",
          image_tag: "registry/app:new",
          commit_sha: "newcommit",
          error_message: null,
          created_at: "2026-07-27T00:00:00Z",
          became_live_at: "2026-07-27T00:01:00Z",
        },
        {
          id: "previous",
          service_id: "service",
          status: "superseded",
          image_tag: "registry/app:known-good",
          commit_sha: "oldcommit",
          error_message: null,
          created_at: "2026-07-26T00:00:00Z",
          became_live_at: "2026-07-26T00:01:00Z",
        },
      ]}
      deploymentUrls={{ previous: "https://d-previous.rudder.test" }}
    />,
  );

  expect(screen.getAllByRole("button", { name: "Restore" })).toHaveLength(1);
  expect(screen.getByRole("link", { name: "d-previous.rudder.test" }).getAttribute("href")).toBe(
    "https://d-previous.rudder.test",
  );
  await user.click(screen.getByRole("button", { name: "Restore" }));
  expect(onRollback).toHaveBeenCalledWith("previous");
});

it("offers redeploy from the Deploys tab", async () => {
  const onRedeploy = vi.fn();
  const user = userEvent.setup();

  render(
    <DeployHistory
      selectedId="live"
      onSelect={vi.fn()}
      onRedeploy={onRedeploy}
      deployments={[
        {
          id: "live",
          service_id: "service",
          status: "live",
          image_tag: "registry/app:current",
          commit_sha: "currentcommit",
          error_message: null,
          created_at: "2026-07-27T00:00:00Z",
          became_live_at: "2026-07-27T00:01:00Z",
        },
      ]}
    />,
  );

  await user.click(screen.getByRole("button", { name: "Redeploy" }));

  expect(onRedeploy).toHaveBeenCalledOnce();
});

it("names the stage a failed release stopped at, in the failure colour", () => {
  render(
    <DeployHistory
      selectedId={null}
      onSelect={vi.fn()}
      deployments={[
        {
          id: "deploy-stage",
          service_id: "service",
          status: "failed",
          image_tag: "registry/app:built",
          commit_sha: "builtcommit",
          error_message: "health check failed",
          created_at: "2026-07-28T00:00:00Z",
          became_live_at: null,
        },
        {
          id: "build-stage",
          service_id: "service",
          status: "failed",
          image_tag: null,
          commit_sha: null,
          error_message: "docker build failed",
          created_at: "2026-07-27T00:00:00Z",
          became_live_at: null,
        },
      ]}
    />,
  );

  expect(screen.getByText("deploy failed").className).toContain("text-status-failed");
  expect(screen.getByText("build failed").className).toContain("text-status-failed");
});

it("labels an operations re-release and never offers to restore a pruned release", () => {
  render(
    <DeployHistory
      selectedId="ops"
      onSelect={vi.fn()}
      onRollback={vi.fn()}
      deployments={[
        {
          id: "ops",
          service_id: "service",
          status: "live",
          image_tag: "registry/app:known-good",
          commit_sha: "samecommit",
          error_message: null,
          reason: "operations",
          created_at: "2026-07-28T00:00:00Z",
          became_live_at: "2026-07-28T00:01:00Z",
        },
        {
          id: "pruned",
          service_id: "service",
          status: "superseded",
          image_tag: "registry/app:old",
          commit_sha: "oldcommit",
          error_message: null,
          created_at: "2026-07-20T00:00:00Z",
          became_live_at: "2026-07-20T00:01:00Z",
          pruned_at: "2026-07-28T00:02:00Z",
        },
      ]}
    />,
  );

  expect(screen.getByText("operations")).toBeTruthy();
  expect(screen.getByText("pruned")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Restore" })).toBeNull();
});

it("says when a release went live rather than calling a superseded one live", () => {
  render(
    <DeployHistory
      selectedId={null}
      onSelect={vi.fn()}
      deployments={[
        {
          id: "previous",
          service_id: "service",
          status: "superseded",
          image_tag: "registry/app:old",
          commit_sha: "oldcommit",
          error_message: null,
          reason: "import",
          created_at: "2026-07-20T00:00:00Z",
          became_live_at: "2026-07-20T00:01:00Z",
        },
      ]}
    />,
  );

  expect(screen.getByText(/^went live /)).toBeTruthy();
  expect(screen.queryByText(/^live /)).toBeNull();
  expect(screen.getByText("import").getAttribute("title")).toBe("Release reason: import");
});
