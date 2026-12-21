import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { getRuntimeTarget } from "@/lib/api";
import type { RuntimeTarget } from "@/lib/types";

const runtime = vi.hoisted(() => ({ data: undefined as RuntimeTarget | undefined }));

vi.mock("@/lib/queries", () => ({ useRuntimeTarget: () => runtime }));

import { RuntimeBadge } from "./runtime-badge";

const EKS: RuntimeTarget = {
  runtime: "kubernetes",
  target: "eks",
  label: "EKS",
  status: "not_verified",
  status_label: "Implemented and contract-tested; never run on a real EKS cluster",
};

describe("RuntimeBadge", () => {
  beforeEach(() => {
    runtime.data = undefined;
  });

  it("renders nothing until the control plane answers", () => {
    const { container } = render(<RuntimeBadge />);
    expect(container.textContent).toBe("");
  });

  it("names the target and carries the server's verification wording", () => {
    runtime.data = EKS;
    render(<RuntimeBadge />);

    const badge = screen.getByLabelText(
      "Runtime target: EKS. Implemented and contract-tested; never run on a real EKS cluster",
    );
    expect(badge.textContent).toContain("runtime · EKS");
    expect(badge.getAttribute("title")).toBe(EKS.status_label);
  });

  it("spells the status out in the detailed form", () => {
    runtime.data = { ...EKS, runtime: "docker", target: "docker", label: "Local Docker", status: "verified", status_label: "Verified locally" };
    render(<RuntimeBadge detailed />);

    expect(screen.getByText("Local Docker")).toBeTruthy();
    expect(screen.getByText("Verified locally")).toBeTruthy();
  });
});

describe("getRuntimeTarget", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("reads the read-only platform endpoint through the same-origin rewrite", async () => {
    const fetch = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => EKS });
    vi.stubGlobal("fetch", fetch);

    await expect(getRuntimeTarget()).resolves.toEqual(EKS);
    expect(fetch.mock.calls[0][0]).toBe("/api/platform/runtime");
    expect(fetch.mock.calls[0][1].method).toBe("GET");
  });
});
