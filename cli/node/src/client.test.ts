import { describe, expect, it, vi } from "vitest";

import { ApiClient, ApiError } from "./client.js";

describe("ApiClient", () => {
  it("adds the token and returns JSON", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ id: "p1" }), { status: 201 }));
    const client = new ApiClient("https://cp.example/", "token", fetcher);

    await expect(client.request("POST", "/projects", { name: "demo" })).resolves.toEqual({ id: "p1" });
    expect(fetcher).toHaveBeenCalledWith("https://cp.example/projects", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({ authorization: "Bearer token" }),
      body: JSON.stringify({ name: "demo" }),
    }));
  });

  it("turns API failures into an actionable error", async () => {
    const client = new ApiClient("https://cp.example", undefined, vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: { message: "No such service" } }), { status: 404 }),
    ));
    await expect(client.request("GET", "/services/missing")).rejects.toMatchObject({ status: 404, message: "No such service" } satisfies Partial<ApiError>);
  });

  it("summarizes request-validation field errors instead of a bare 422", async () => {
    const client = new ApiClient("https://cp.example", "token", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      code: "validation_error",
      message: "request validation failed",
      details: { errors: [{ loc: ["header", "If-Match"], msg: "Field required", type: "missing" }] },
    }), { status: 422 })));
    await expect(client.request("PATCH", "/services/s/operations", {})).rejects.toMatchObject({ status: 422, message: "request validation failed: header.If-Match: Field required" });
  });

  it("shows the control plane's restore refusal verbatim", async () => {
    const message = "Restore is not available: Rudder takes PostgreSQL backups but has no recovery-cluster cutover yet.";
    const client = new ApiClient("https://cp.example", "token", vi.fn().mockResolvedValue(new Response(JSON.stringify({ code: "invalid_request", message, details: {} }), { status: 422 })));
    await expect(client.request("POST", "/services/s/operations/data/restore", {})).rejects.toMatchObject({ status: 422, message });
  });

  it("returns response headers for compare-and-swap writes", async () => {
    const client = new ApiClient("https://cp.example", "token", vi.fn().mockResolvedValue(new Response("[]", { status: 200, headers: { ETag: '"7"' } })));
    const { body, headers } = await client.requestWithHeaders("GET", "/services/s/operations?format=list");
    expect(body).toEqual([]);
    expect(headers.get("etag")).toBe('"7"');
  });

  it("parses SSE log frames: keeps indentation, skips keepalives, and stops at the end event", async () => {
    const wire = ": keepalive\n\ndata: step 1\ndata:   indented\ndata: \n\nevent: end\ndata: failed\n\ndata: never read\n\n";
    const client = new ApiClient("https://cp.example", "token", vi.fn().mockResolvedValue(new Response(wire, { status: 200 })));
    const events = [];
    for await (const event of client.stream("/deployments/d/build-log")) events.push(event);
    expect(events).toEqual([
      { type: "line", text: "step 1" },
      { type: "line", text: "  indented" },
      { type: "end", outcome: "failed" },
    ]);
  });

  it("surfaces the stream's error message rather than a bare status", async () => {
    const client = new ApiClient("https://cp.example", "token", vi.fn().mockResolvedValue(new Response(JSON.stringify({ code: "http_404", message: "No runtime log collected yet", details: {} }), { status: 404 })));
    const drain = async () => { for await (const _ of client.stream("/services/s/runtime-log")) void _; };
    await expect(drain()).rejects.toMatchObject({ status: 404, message: "No runtime log collected yet" });
  });
});
