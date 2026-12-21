import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, isNotFound, streamRuntimeLog } from "./api";

function sse(...frames: string[]) {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const frame of frames) controller.enqueue(encoder.encode(frame));
      controller.close();
    },
  });
  return { ok: true, status: 200, statusText: "OK", body };
}

function handlers() {
  return { onOpen: vi.fn(), onLines: vi.fn(), onEnd: vi.fn() };
}

describe("runtime log stream", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("follows the service's runtime log and ignores keepalives", async () => {
    const fetch = vi.fn().mockResolvedValue(
      sse("data: listening on :8080\ndata: GET / 200\n\n", ": keepalive\n\n", "data: GET /health 200\n\n"),
    );
    vi.stubGlobal("fetch", fetch);
    const on = handlers();

    await streamRuntimeLog("service id", on, new AbortController().signal);

    expect(fetch.mock.calls[0][0]).toBe("/api/services/service%20id/runtime-log?follow=true");
    expect(fetch.mock.calls[0][1].headers.Accept).toBe("text/event-stream");
    expect(on.onOpen).toHaveBeenCalledOnce();
    expect(on.onLines.mock.calls.flatMap(([lines]) => lines)).toEqual([
      "listening on :8080",
      "GET / 200",
      "GET /health 200",
    ]);
    expect(on.onEnd).not.toHaveBeenCalled();
  });

  it("reads a snapshot without following and reports its end", async () => {
    const fetch = vi.fn().mockResolvedValue(sse("data: last line\n\n", "event: end\ndata: snapshot\n\n"));
    vi.stubGlobal("fetch", fetch);
    const on = handlers();

    await streamRuntimeLog("service", on, new AbortController().signal, { follow: false });

    expect(fetch.mock.calls[0][0]).toBe("/api/services/service/runtime-log?follow=false");
    expect(on.onLines).toHaveBeenCalledWith(["last line"]);
    expect(on.onEnd).toHaveBeenCalledWith("snapshot");
  });

  it("rejects with a 404 ApiError when nothing has been collected", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 404,
        statusText: "Not Found",
        json: async () => ({ detail: "No runtime log collected yet" }),
      }),
    );
    const on = handlers();

    const failure = await streamRuntimeLog("service", on, new AbortController().signal).catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    expect(isNotFound(failure)).toBe(true);
    expect((failure as ApiError).message).toBe("No runtime log collected yet");
    expect(on.onOpen).not.toHaveBeenCalled();
  });
});
