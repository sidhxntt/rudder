import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiError, type RuntimeLogHandlers } from "@/lib/api";

const { streamRuntimeLog } = vi.hoisted(() => ({ streamRuntimeLog: vi.fn() }));

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  streamRuntimeLog,
}));

import { MAX_RUNTIME_LOG_LINES, RUNTIME_LOG_RETRY_MS, RuntimeLogs } from "./runtime-logs";

it("keeps two thousand lines on screen by default", () => {
  expect(MAX_RUNTIME_LOG_LINES).toBe(2_000);
});

type Call = [string, RuntimeLogHandlers, AbortSignal, { follow?: boolean } | undefined];

function lastCall(): Call {
  return streamRuntimeLog.mock.calls.at(-1) as Call;
}

beforeEach(() => {
  streamRuntimeLog.mockReset();
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => vi.useRealTimers());

it("follows a running service's runtime log", async () => {
  streamRuntimeLog.mockImplementation(() => new Promise(() => undefined));

  render(<RuntimeLogs serviceId="web" serviceName="web" running />);

  const [serviceId, handlers, , options] = lastCall();
  expect(serviceId).toBe("web");
  expect(options).toEqual({ follow: true });
  expect(screen.getByText("Opening stream")).toBeTruthy();

  act(() => {
    handlers.onOpen?.();
    handlers.onLines(["listening on :8080", "GET / 200"]);
  });

  expect(screen.getByText("live")).toBeTruthy();
  expect(screen.getByText("listening on :8080")).toBeTruthy();
  expect(screen.getByText("GET / 200")).toBeTruthy();
  expect(screen.getByText("$ rudder logs web --runtime --follow")).toBeTruthy();
});

it("aborts the stream when the panel unmounts", () => {
  streamRuntimeLog.mockImplementation(() => new Promise(() => undefined));

  const { unmount } = render(<RuntimeLogs serviceId="web" serviceName="web" running />);
  const [, , signal] = lastCall();
  unmount();

  expect(signal.aborted).toBe(true);
});

it("reads retained output once, without following, when nothing is running", async () => {
  let handlers: RuntimeLogHandlers | undefined;
  streamRuntimeLog.mockImplementation((_id: string, on: RuntimeLogHandlers) => {
    handlers = on;
    return Promise.resolve().then(() => {
      on.onOpen?.();
      on.onLines(["shutting down"]);
      on.onEnd("snapshot");
    });
  });

  render(<RuntimeLogs serviceId="web" serviceName="web" running={false} />);

  expect(lastCall()[3]).toEqual({ follow: false });
  expect(await screen.findByText("shutting down")).toBeTruthy();
  expect(handlers).toBeDefined();
  expect(screen.getByText("retained output")).toBeTruthy();
  expect(screen.getByText(/No instance is running\. This is the output Rudder retained/)).toBeTruthy();
});

it("says there is no runtime output when a stopped service has no log", async () => {
  streamRuntimeLog.mockRejectedValue(new ApiError(404, "http_404", "No runtime log collected yet"));

  render(<RuntimeLogs serviceId="web" serviceName="web" running={false} />);

  expect(await screen.findByText("No runtime output")).toBeTruthy();
  expect(screen.getByText(/Deploy it to start a running instance/)).toBeTruthy();
  expect(streamRuntimeLog).toHaveBeenCalledTimes(1);
});

it("waits and retries while a running service's first snapshot is collected", async () => {
  vi.useFakeTimers();
  streamRuntimeLog
    .mockRejectedValueOnce(new ApiError(404, "http_404", "No runtime log collected yet"))
    .mockImplementation(() => new Promise(() => undefined));

  render(<RuntimeLogs serviceId="web" serviceName="web" running />);
  await act(async () => {
    await Promise.resolve();
  });

  expect(screen.getByText("Waiting for output")).toBeTruthy();
  expect(streamRuntimeLog).toHaveBeenCalledTimes(1);

  await act(async () => {
    vi.advanceTimersByTime(RUNTIME_LOG_RETRY_MS);
  });

  expect(streamRuntimeLog).toHaveBeenCalledTimes(2);
});

it("shows a stream failure and reconnects on request", async () => {
  const user = userEvent.setup();
  streamRuntimeLog
    .mockRejectedValueOnce(new ApiError(403, "forbidden", "not allowed"))
    .mockImplementation(() => new Promise(() => undefined));

  render(<RuntimeLogs serviceId="web" serviceName="web" running />);

  expect(await screen.findByText("Stream disconnected")).toBeTruthy();
  expect(screen.getByText("not allowed")).toBeTruthy();

  await user.click(screen.getByRole("button", { name: "Reconnect" }));

  expect(streamRuntimeLog).toHaveBeenCalledTimes(2);
  expect(screen.getByText("Opening stream")).toBeTruthy();
});

it("says so when the control plane closes a followed stream", async () => {
  streamRuntimeLog.mockResolvedValue(undefined);

  render(<RuntimeLogs serviceId="web" serviceName="web" running />);

  expect(await screen.findByText("Stream closed")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Reconnect" })).toBeTruthy();
});

it("keeps only the tail of a long runtime log, numbered by position", () => {
  streamRuntimeLog.mockImplementation(() => new Promise(() => undefined));

  render(<RuntimeLogs serviceId="web" serviceName="web" running maxLines={10} />);
  const [, handlers] = lastCall();
  const total = 15;

  act(() => {
    handlers.onOpen?.();
    handlers.onLines(Array.from({ length: total }, (_, index) => `line ${index + 1}`));
  });

  expect(screen.queryByText("line 5")).toBeNull();
  expect(screen.getByText("line 6")).toBeTruthy();
  expect(screen.getByText(`line ${total}`)).toBeTruthy();
  expect(screen.getByText(/Showing the last 10 lines/)).toBeTruthy();
  expect(screen.getAllByRole("listitem")).toHaveLength(10);
  expect(screen.getByText("006")).toBeTruthy();
});
