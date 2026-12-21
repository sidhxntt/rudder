import { describe, expect, it } from "vitest";

import { formatCreated, formatDeployment, formatDeploymentHistory, formatEnvironments, formatNodes, formatProjects, formatQueuedDeployment, formatRestored, formatServices, formatTable, formatTimestamp, formatVariables, formatWhoami, isRestorable } from "./format.js";

const live = { id: "0bf956ba-0000-4000-8000-000000000001", service_id: "s", status: "live", image_tag: "registry/app:ffe1150", commit_sha: "ffe1150a1b2c3d4e5f60718293a4b5c6d7e8f901", error_message: null, reason: "operations", created_at: "2026-12-21T08:10:42Z", became_live_at: "2026-12-21T08:11:00Z", pruned_at: null };
const superseded = { ...live, id: "7305c219-0000-4000-8000-000000000002", status: "superseded", reason: null, commit_sha: "9100cab2b8d1e0c4f5a6b7c8d9e0f1a2b3c4d5e6", created_at: "2026-12-21T07:55:00Z" };
const pruned = { ...superseded, id: "aaaa0000-0000-4000-8000-000000000003", pruned_at: "2026-12-21T08:00:00Z", created_at: "2026-12-20T09:00:00Z" };
const failedBuild = { ...superseded, id: "bbbb0000-0000-4000-8000-000000000004", status: "failed", image_tag: null, commit_sha: null, error_message: "docker build exited 1" };

describe("formatTable", () => {
  it("pads every column to its widest cell without trailing spaces", () => {
    expect(formatTable(["A", "LONG"], [["xyz", "1"], ["", "22"]])).toBe("A    LONG\nxyz  1\n     22");
  });
});

describe("rudder history", () => {
  it("is a table with the live marker, status, commit, label and creation time", () => {
    const lines = formatDeploymentHistory([live, superseded, pruned, failedBuild])!.split("\n");

    expect(lines[0]).toMatch(/^\s+ID\s+STATUS\s+COMMIT\s+LABEL\s+CREATED$/);
    expect(lines[1]).toMatch(/^\*\s+0bf956ba-0000-4000-8000-000000000001\s+live\s+ffe1150\s+operations\s+2026-12-21 08:10 UTC$/);
    expect(lines[2]).toMatch(/^\s+7305c219-\S+\s+superseded\s+9100cab\s+—\s+2026-12-21 07:55 UTC$/);
    expect(lines[3]).toMatch(/^\s+aaaa0000-\S+\s+superseded\s+9100cab\s+pruned\s+2026-12-20 09:00 UTC$/);
    expect(lines[4]).toMatch(/^\s+bbbb0000-\S+\s+build failed\s+—\s+—\s+/);
    expect(lines.slice(6)).toEqual([
      "* live release.",
      "Restore a superseded release with `rudder rollback ID`; nothing is rebuilt.",
      "Pruned releases cannot be restored; redeploy their commit instead.",
      "`rudder deployment ID` shows why a release failed.",
    ]);
  });

  it("names a deploy-stage failure the way the web console does", () => {
    expect(formatDeploymentHistory([{ ...live, status: "failed", reason: null }])).toContain("deploy failed");
  });

  it("says when there is nothing to show, and falls back for an unexpected shape", () => {
    expect(formatDeploymentHistory([])).toBe("No deployments yet. Run `rudder deploy` to create the first release.");
    expect(formatDeploymentHistory({ detail: "odd" })).toBeUndefined();
  });

  it("never offers the live or a pruned release as a restore target", () => {
    expect(isRestorable(live)).toBe(false);
    expect(isRestorable(pruned)).toBe(false);
    expect(isRestorable(superseded)).toBe(true);
    expect(isRestorable({ ...superseded, image_tag: null })).toBe(false);
  });
});

describe("one deployment", () => {
  it("lists its fields, labels and pruning", () => {
    const text = formatDeployment(pruned)!;

    expect(text).toContain("Deployment: aaaa0000-0000-4000-8000-000000000003");
    expect(text).toContain("Status:     superseded");
    expect(text).toContain("Label:      pruned");
    expect(text).toContain("Pruned:     2026-12-21 08:00 UTC; cannot be restored, redeploy its commit instead");
    expect(formatDeployment(live)).toContain("Status:     live (serving traffic)");
    expect(formatDeployment(live)).toContain("Label:      operations");
    expect(formatDeployment(failedBuild)).toContain("Error:      docker build exited 1");
  });

  it("explains a queued deploy and a restore", () => {
    expect(formatQueuedDeployment({ id: "d-1", status: "queued" })).toBe("Deployment d-1 queued.\nFollow it with `rudder logs --deployment d-1 --follow`, or check it with `rudder deployment d-1`.");
    expect(formatRestored(superseded)).toBe("Restored deployment 7305c219-0000-4000-8000-000000000002 (9100cab); it is superseded. No build was started.");
    expect(formatRestored({ ...superseded, status: "live" })).toContain("it is live.");
  });
});

describe("resource lists", () => {
  it("prints projects, environments, services, variables and nodes as tables", () => {
    expect(formatProjects([{ id: "p-1", name: "shop", created_at: "2026-12-01T00:00:00Z" }])).toBe("NAME  ID   CREATED\nshop  p-1  2026-12-01 00:00 UTC");
    expect(formatEnvironments([{ id: "e-1", name: "pr-12", is_production: false, github_pr_number: 12, created_at: "2026-12-01T00:00:00Z" }])).toContain("pr-12  e-1  no          #12");
    const services = formatServices([
      { id: "s-1", name: "api", kind: "app", source_repo: "acme/api", source_branch: "main", container_port: 8080, build_config: {} },
      { id: "s-2", name: "cache", kind: "app", source_repo: null, source_branch: "main", container_port: 6379, build_config: { managed_image: "redis:7" } },
    ])!;
    expect(services).toContain("api    app   acme/api@main  8080");
    expect(services).toContain("cache  app   redis:7        6379");
    expect(formatVariables([{ key: "DATABASE_URL", is_reference: true }, { key: "PORT", is_reference: false }])).toBe("KEY           TYPE\nDATABASE_URL  reference\nPORT          value");
    expect(formatNodes([{ id: "n-1", hostname: "kind-worker", effective_status: "online", role: "worker", current_instance_count: 3, healthy_instance_count: 2, cpu_total: 4, cpu_allocated: 1.5, memory_total_mb: 8192, memory_allocated_mb: 1024, heartbeat_age_seconds: 4.2 }])).toContain("kind-worker  online  worker  2/3 healthy  1.5/4  1024/8192 MB  4s ago");
  });

  it("says how to create the first one when a list is empty", () => {
    expect(formatProjects([])).toBe("No projects. Create one with `rudder project create NAME`.");
    expect(formatServices([])).toContain("rudder service create NAME");
  });

  it("confirms a create and who is signed in", () => {
    expect(formatCreated("service")({ id: "s-1", name: "api" })).toBe("Created service api (s-1).");
    expect(formatCreated("service")({})).toBeUndefined();
    expect(formatWhoami({ github_login: "octo", email: "octo@example.com" })).toBe("Signed in as octo (octo@example.com).");
  });

  it("formats timestamps in UTC and tolerates missing ones", () => {
    expect(formatTimestamp("2026-12-21T08:10:42.123+00:00")).toBe("2026-12-21 08:10 UTC");
    expect(formatTimestamp(null)).toBe("—");
    expect(formatTimestamp("not a date")).toBe("—");
  });
});
