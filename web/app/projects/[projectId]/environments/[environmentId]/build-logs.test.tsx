import { act, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { BuildLogHandlers } from "@/lib/api";
import type { Deployment } from "@/lib/types";

const { streamBuildLog, diagnoseBuildFailure } = vi.hoisted(() => ({
  streamBuildLog: vi.fn(),
  diagnoseBuildFailure: vi.fn(),
}));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  streamBuildLog,
  diagnoseBuildFailure,
}));

import { BuildLogs, buildLogStatus, followButtonLabel } from "./build-logs";

function deployment(overrides: Partial<Deployment>): Deployment {
  return {
    id: "deployment",
    service_id: "service",
    status: "failed",
    image_tag: null,
    commit_sha: "abcdef1234",
    error_message: null,
    created_at: "2026-12-21T00:00:00Z",
    became_live_at: null,
    ...overrides,
  };
}

beforeEach(() => {
  streamBuildLog.mockReset();
  diagnoseBuildFailure.mockReset();
  diagnoseBuildFailure.mockResolvedValue({ enabled: false, model_generated: true, diagnosis: null });
  Element.prototype.scrollIntoView = vi.fn();
});

describe("build log header", () => {
  it("calls a failure after a built image a deploy failure, never live", () => {
    const status = buildLogStatus(
      { phase: "ended", outcome: "failed" },
      { status: "failed", image_tag: "registry/app:abc" },
    );
    expect(status).toEqual({ label: "deploy failed", tone: "failed" });
  });

  it("calls a failure with no image a build failure", () => {
    expect(buildLogStatus({ phase: "ended", outcome: "failed" }, { status: "failed", image_tag: null })).toEqual({
      label: "build failed",
      tone: "failed",
    });
  });

  it("trusts the end frame even before the deployment record catches up", () => {
    expect(
      buildLogStatus({ phase: "ended", outcome: "failed" }, { status: "deploying", image_tag: "registry/app:abc" }),
    ).toEqual({ label: "deploy failed", tone: "failed" });
  });

  it("marks a successful release as deployed, in the live colour", () => {
    expect(buildLogStatus({ phase: "ended", outcome: "succeeded" }, { status: "live", image_tag: "x" })).toEqual({
      label: "deployed",
      tone: "live",
    });
  });

  it("says which stage is in flight while the log streams", () => {
    expect(buildLogStatus({ phase: "streaming" }, { status: "building", image_tag: null }).label).toBe("building…");
    expect(buildLogStatus({ phase: "streaming" }, { status: "deploying", image_tag: "x" }).label).toBe("deploying…");
  });

  it("never claims to be following a finished log", () => {
    expect(followButtonLabel({ phase: "streaming" }, true)).toBe("Following");
    expect(followButtonLabel({ phase: "streaming" }, false)).toBe("Follow output");
    expect(followButtonLabel({ phase: "ended", outcome: "failed" }, true)).toBe("Log complete");
  });
});

it("renders a finished deploy-stage failure as failed and complete", async () => {
  streamBuildLog.mockImplementation(() => new Promise(() => undefined));
  const failed = deployment({
    image_tag: "registry/app:abc",
    error_message: "health check did not pass",
  });

  render(<BuildLogs deployment={failed} />);
  const handlers = streamBuildLog.mock.calls.at(-1)?.[1] as BuildLogHandlers;
  await act(async () => {
    handlers.onLines(["built registry/app:abc", "DEPLOYMENT FAILED: health check did not pass"]);
    handlers.onEnd("failed");
  });

  const badge = screen.getByTestId("build-log-status");
  expect(badge.textContent).toBe("deploy failed");
  expect(badge.className).toContain("text-status-failed");
  expect(badge.className).not.toContain("text-status-live");
  expect(screen.getByRole("button", { name: "Log complete" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Following" })).toBeNull();
  expect(screen.getByText("Deploy failed")).toBeTruthy();
  expect(screen.queryByText("Build failed")).toBeNull();
});
