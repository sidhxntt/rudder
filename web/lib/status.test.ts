import { describe, expect, it } from "vitest";

import { deploymentReasonTitle, deploymentStatusLabel, deploymentUrls, domainUrl, failedStage, isRestorable, restoreCandidates, serviceUrl } from "./status";
import type { Domain, Service } from "./types";

function domain(overrides: Partial<Domain>): Domain {
  return {
    id: "domain",
    hostname: "web.production.localhost",
    environment_id: "environment",
    target_type: "service",
    service_id: "web",
    deployment_id: null,
    is_system: true,
    tls_enabled: false,
    created_at: "2026-12-01T00:00:00Z",
    ...overrides,
  };
}

const web = { id: "web" } as Service;

describe("domain URLs", () => {
  it("links to the URL the control plane computed, Traefik port included", () => {
    const local = domain({ url: "http://web.production.localhost:8082" });

    expect(domainUrl(local)).toBe("http://web.production.localhost:8082");
    expect(serviceUrl(web, [local])).toBe("http://web.production.localhost:8082");
  });

  it("falls back to the hostname only when the control plane sends no url", () => {
    expect(domainUrl(domain({}))).toBe("http://web.production.localhost");
    expect(domainUrl(domain({ tls_enabled: true }))).toBe("https://web.production.localhost");
  });

  it("uses only the service's system domain for its public URL", () => {
    const custom = domain({ id: "custom", is_system: false, url: "https://shop.example.com" });

    expect(serviceUrl(web, [custom])).toBeNull();
    expect(serviceUrl({ id: "db" } as Service, [domain({ url: "http://x:8082" })])).toBeNull();
  });

  it("maps each deployment-pinned domain to its computed URL", () => {
    const pinned = domain({
      id: "pinned",
      hostname: "d-abc.localhost",
      target_type: "deployment",
      service_id: null,
      deployment_id: "deployment-1",
      is_system: false,
      url: "http://d-abc.localhost:8082",
    });
    const legacy = domain({
      id: "legacy",
      hostname: "d-def.localhost",
      target_type: "deployment",
      service_id: null,
      deployment_id: "deployment-2",
      is_system: false,
    });

    expect(deploymentUrls([domain({}), pinned, legacy])).toEqual({
      "deployment-1": "http://d-abc.localhost:8082",
      "deployment-2": "http://d-def.localhost",
    });
  });
});

describe("release failure stage", () => {
  it("names the deploy stage when the build produced an image", () => {
    expect(failedStage({ image_tag: "registry/app:abc" })).toBe("deploy");
    expect(deploymentStatusLabel({ status: "failed", image_tag: "registry/app:abc" })).toBe("deploy failed");
  });

  it("names the build stage when no image was ever produced", () => {
    expect(failedStage({ image_tag: null })).toBe("build");
    expect(deploymentStatusLabel({ status: "failed", image_tag: null })).toBe("build failed");
  });

  it("leaves every other status as the API's own word", () => {
    expect(deploymentStatusLabel({ status: "live", image_tag: "registry/app:abc" })).toBe("live");
    expect(deploymentStatusLabel({ status: "building", image_tag: null })).toBe("building");
  });
});

describe("restore candidates", () => {
  const release = { image_tag: "registry/app:a", pruned_at: null };

  it("are superseded releases that still have their image and were not pruned", () => {
    expect(isRestorable({ ...release, status: "superseded" })).toBe(true);
    expect(isRestorable({ ...release, status: "live" })).toBe(false);
    expect(isRestorable({ ...release, status: "superseded", pruned_at: "2026-12-21T08:00:00Z" })).toBe(false);
    expect(isRestorable({ ...release, status: "superseded", image_tag: null })).toBe(false);
    expect(isRestorable({ ...release, status: "failed" })).toBe(false);
  });

  it("keep their order and leave out the live release", () => {
    const live = { ...release, id: "live", status: "live" as const };
    const previous = { ...release, id: "previous", status: "superseded" as const };
    expect(restoreCandidates([live, previous]).map((deployment) => deployment.id)).toEqual(["previous"]);
  });

  it("explain the operations label", () => {
    expect(deploymentReasonTitle("operations")).toMatch(/re-released to apply service operations/);
    expect(deploymentReasonTitle("import")).toBe("Release reason: import");
  });
});
