import { describe, expect, it, vi } from "vitest";

import { ApiError } from "./client.js";
import { currentDeployments, formatCompactStatus, loadRuntimeTarget, reasonLabel, releaseSummary, toStatusAdvisorInput, type RuntimeTarget, type StatusRow } from "./status.js";

const rows: StatusRow[] = [
  {
    service: { id: "app-1", name: "app", kind: "app" },
    deployments: [{ id: "release-1", status: "live", commit_sha: "106b06e83c903352050942790f1b8569d9de62f7", error_message: null }],
    instances: [{ deployment_id: "release-1", status: "healthy" }, { deployment_id: "old-release", status: "stopped" }],
  },
  {
    service: { id: "db-1", name: "postgres", kind: "database", build_config: { managed_by_service_id: "app-1" } },
    deployments: [{ id: "release-1", status: "failed", commit_sha: null, error_message: "Could not start the Compose project. compose_error: registry unavailable" }],
    instances: [],
  },
];

describe("formatCompactStatus", () => {
  it("summarizes the latest deployment and healthy instances for each service", () => {
    const output = formatCompactStatus(rows);

    expect(output).toContain("Rudder status · 2 services");
    expect(output).toContain("app");
    expect(output).toContain("live");
    expect(output).toContain("1/1 release containers healthy");
    expect(output).toContain("106b06e");
  });

  it("marks a failed latest deployment with a short readable reason", () => {
    const output = formatCompactStatus(rows);

    expect(output).toContain("postgres");
    expect(output).toContain("failed");
    expect(output).toContain("registry unavailable");
    expect(output).toContain("managed by app");
  });
});

describe("the deployment status reports", () => {
  // Live regression: after a rollback the newest deployment (9100cab) is
  // superseded and an older one (ffe1150) is live. The API lists newest first,
  // and a managed child lists its release owner's deployments.
  const superseded = { id: "7305c219", status: "superseded", commit_sha: "9100cab2b8d1e0c4f5a6b7c8d9e0f1a2b3c4d5e6", error_message: null };
  const live = { id: "0bf956ba", status: "live", commit_sha: "ffe1150a1b2c3d4e5f60718293a4b5c6d7e8f901", error_message: null };
  const afterRollback: StatusRow[] = [
    {
      service: { id: "app-1", name: "rudder-e2e-sample", kind: "app" },
      deployments: [superseded, live],
      instances: [
        { deployment_id: "0bf956ba", status: "healthy" },
        { deployment_id: "0bf956ba", status: "healthy" },
        { deployment_id: "7305c219", status: "stopped" },
      ],
    },
    {
      service: { id: "db-1", name: "postgres", kind: "database", build_config: { managed_by_service_id: "app-1" } },
      deployments: [superseded, live],
      instances: [],
    },
  ];

  it("is the live deployment after a rollback, not the newest superseded one", () => {
    const lines = formatCompactStatus(afterRollback).split("\n");

    expect(lines).toContain("rudder-e2e-sample · live · 2/2 release containers healthy · ffe1150");
    expect(lines).toContain("postgres · live · managed by rudder-e2e-sample · ffe1150");
    expect(lines.join("\n")).not.toContain("superseded");
    expect(lines.join("\n")).not.toContain("9100cab");
  });

  it("mentions a newer failed deployment beside the live one, with its reason", () => {
    const failed = { id: "f-1", status: "failed", commit_sha: "9100cab2b8d1e0c4f5a6b7c8d9e0f1a2b3c4d5e6", error_message: "compose_error: image pull failed" };
    const output = formatCompactStatus([{ ...afterRollback[0]!, deployments: [failed, live] }]);

    expect(output).toContain("rudder-e2e-sample · live · 2/2 release containers healthy · ffe1150 · latest 9100cab failed\n  ↳ image pull failed");
  });

  it("mentions a newer in-flight deployment beside the live one", () => {
    const building = { id: "b-1", status: "building", commit_sha: null, error_message: null };
    const output = formatCompactStatus([{ ...afterRollback[0]!, deployments: [building, live] }]);

    expect(output).toContain("rudder-e2e-sample · live · 2/2 release containers healthy · ffe1150 · latest building");
  });

  it("falls back to the newest deployment when none is live", () => {
    expect(currentDeployments([superseded, { ...live, status: "superseded" }])).toEqual({ current: superseded, latest: undefined });
    expect(currentDeployments([])).toEqual({ current: undefined, latest: undefined });
  });

  it("gives the AI explanation the live deployment too", () => {
    const input = toStatusAdvisorInput(afterRollback);

    expect(input.logs).toEqual([
      "rudder-e2e-sample: live, 2/2 release containers healthy, commit ffe1150",
      "postgres: live, managed by rudder-e2e-sample, commit ffe1150",
    ]);
  });
});

it("builds a bounded status snapshot for the read-only AI explanation", () => {
  const input = toStatusAdvisorInput(rows);

  expect(input.logs).toEqual(expect.arrayContaining([expect.stringContaining("app: live, 1/1 release containers healthy, commit 106b06e")]));
  expect(input.logs).toEqual(expect.arrayContaining([expect.stringContaining("postgres: failed, managed by app")]));
  expect(input.logs.join("\n")).not.toContain("service_id");
  expect(input.service_config).toEqual({ source: "rudder-cli-status" });
});

describe("runtime target", () => {
  const kind: RuntimeTarget = {
    runtime: "kubernetes",
    target: "kind",
    label: "Kind",
    status: "verified",
    status_label: "Verified locally",
  };

  it("adds a Runtime row under the heading when the control plane reports one", () => {
    const output = formatCompactStatus(rows, kind).split("\n");

    expect(output[0]).toBe("Rudder status · 2 services");
    expect(output[1]).toBe("Runtime · Kind · Verified locally");
  });

  it("omits the Runtime row when the control plane does not report one", () => {
    expect(formatCompactStatus(rows, null)).not.toContain("Runtime");
    expect(formatCompactStatus(rows)).not.toContain("Runtime");
  });

  it("reads GET /platform/runtime", async () => {
    const request = vi.fn().mockResolvedValue(kind);

    await expect(loadRuntimeTarget({ request })).resolves.toEqual(kind);
    expect(request).toHaveBeenCalledWith("GET", "/platform/runtime");
  });

  it("tolerates an older control plane without the endpoint", async () => {
    const request = vi.fn().mockRejectedValue(new ApiError(404, "Not Found"));

    await expect(loadRuntimeTarget({ request })).resolves.toBeNull();
  });

  it("does not hide other failures, such as an expired session", async () => {
    const request = vi.fn().mockRejectedValue(new ApiError(401, "Invalid or expired token"));

    await expect(loadRuntimeTarget({ request })).rejects.toThrow("Invalid or expired token");
  });
});

describe("an operations re-release", () => {
  it("is labelled, so it does not read as a duplicate deploy of the same commit", () => {
    const operations = { id: "op-1", status: "live", commit_sha: "ffe1150a1b2c3d4e5f60718293a4b5c6d7e8f901", error_message: null, reason: "operations" };
    const rows: StatusRow[] = [
      { service: { id: "app-1", name: "web", kind: "app" }, deployments: [operations], instances: [{ deployment_id: "op-1", status: "healthy" }] },
    ];

    expect(formatCompactStatus(rows)).toContain("web · live · 1/1 release containers healthy · ffe1150 (operations re-release)");
    expect(toStatusAdvisorInput(rows).logs[0]).toContain("commit ffe1150 (operations re-release)");
    expect(reasonLabel({ reason: null })).toBe("");
  });
});

describe("an image service's release labels", () => {
  // Kind E2E: an image service (no commit SHA) re-released for operations
  // showed no label, while a source service showed one.
  const operations = { id: "op-1", status: "live", commit_sha: null, error_message: null, reason: "operations" };
  const rows: StatusRow[] = [
    { service: { id: "cache-1", name: "cache", kind: "app" }, deployments: [operations], instances: [{ deployment_id: "op-1", status: "healthy" }] },
  ];

  it("shows the operations label without a commit", () => {
    expect(formatCompactStatus(rows)).toContain("cache · live · 1/1 release containers healthy · (operations re-release)");
    expect(toStatusAdvisorInput(rows).logs[0]).toBe("cache: live, 1/1 release containers healthy, operations re-release");
  });

  it("marks a pruned release, alone or beside a reason", () => {
    const pruned = { id: "old", status: "superseded", commit_sha: "9100cab2b8d1e0c4f5a6b7c8d9e0f1a2b3c4d5e6", error_message: null, pruned_at: "2026-12-21T08:00:00Z" };
    expect(formatCompactStatus([{ ...rows[0]!, deployments: [pruned] }])).toContain("· 9100cab (pruned)");
    expect(releaseSummary({ commit_sha: null, reason: "operations", pruned_at: "2026-12-21T08:00:00Z" })).toBe("(operations re-release, pruned)");
    expect(releaseSummary({ commit_sha: null, reason: null, pruned_at: null })).toBeUndefined();
  });

  it("labels a newer in-flight operations re-release of an image service", () => {
    const live = { id: "l-1", status: "live", commit_sha: null, error_message: null };
    const deploying = { id: "d-1", status: "deploying", commit_sha: null, error_message: null, reason: "operations" };
    expect(formatCompactStatus([{ ...rows[0]!, deployments: [deploying, live] }])).toContain("latest (operations re-release) deploying");
  });
});
