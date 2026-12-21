export class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly detail?: unknown) { super(message); }
}

export type FetchLike = typeof fetch;

/** One parsed server-sent event from a Rudder log stream. */
export type StreamEvent = { type: "line"; text: string } | { type: "end"; outcome: string };

export class ApiClient {
  readonly baseUrl: string;
  constructor(baseUrl: string, private readonly token?: string, private readonly fetcher: FetchLike = fetch) {
    this.baseUrl = baseUrl.replace(/\/$/, "");
  }

  async request(method: string, path: string, body?: unknown, extraHeaders: Record<string, string> = {}): Promise<unknown> {
    return (await this.requestWithHeaders(method, path, body, extraHeaders)).body;
  }

  /** Like `request`, but also returns response headers (the operations API carries its version in `ETag`). */
  async requestWithHeaders(method: string, path: string, body?: unknown, extraHeaders: Record<string, string> = {}): Promise<{ body: unknown; headers: Headers }> {
    let response: Response;
    try {
      response = await this.fetcher(new URL(path, `${this.baseUrl}/`).toString(), {
        method,
        headers: { accept: "application/json", ...(body === undefined ? {} : { "content-type": "application/json" }), ...(this.token ? { authorization: `Bearer ${this.token}` } : {}), ...extraHeaders },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
    } catch (cause) {
      throw new ApiError(0, `Cannot reach the Rudder control plane at ${this.baseUrl}.`, cause);
    }
    if (response.status === 204) return { body: null, headers: response.headers };
    const text = await response.text();
    const parsed: unknown = text ? safeJson(text) : null;
    if (!response.ok) throw apiErrorFrom(response.status, parsed);
    return { body: parsed, headers: response.headers };
  }

  /**
   * Read a Rudder SSE log stream (`control-plane/rudder_cp/logs/sse.py`):
   * `data:` lines are log output, `:` lines are keepalives, and
   * `event: end` carries the terminal outcome (`succeeded`, `failed`, or
   * `snapshot`) right before the server closes the stream.
   */
  async *stream(path: string): AsyncGenerator<StreamEvent> {
    let response: Response;
    try {
      response = await this.fetcher(new URL(path, `${this.baseUrl}/`).toString(), { headers: { accept: "text/event-stream", ...(this.token ? { authorization: `Bearer ${this.token}` } : {}) } });
    } catch (cause) {
      throw new ApiError(0, `Cannot reach the Rudder control plane at ${this.baseUrl}.`, cause);
    }
    if (!response.ok) {
      const text = await response.text().catch(() => "");
      throw apiErrorFrom(response.status, text ? safeJson(text) : null);
    }
    if (!response.body) throw new ApiError(response.status, "The log stream response had no body.");
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    try {
      while (true) {
        const { done, value } = await reader.read(); if (done) break;
        buffer += value;
        const frames = buffer.split("\n\n"); buffer = frames.pop() ?? "";
        for (const frame of frames) {
          const parsed = parseFrame(frame);
          if (parsed.event === "end") { yield { type: "end", outcome: parsed.data.join("") }; return; }
          // A chunk that ends in a newline renders a trailing empty `data:` line; it is not output.
          while (parsed.data.length && parsed.data[parsed.data.length - 1] === "") parsed.data.pop();
          for (const text of parsed.data) yield { type: "line", text };
        }
      }
    } finally {
      await reader.cancel().catch(() => undefined);
    }
  }
}

function parseFrame(frame: string): { event: string | null; data: string[] } {
  let event: string | null = null;
  const data: string[] = [];
  for (const raw of frame.split("\n")) {
    const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
    if (!line || line.startsWith(":")) continue;
    if (line.startsWith("event:")) { event = line.slice(6).trimStart(); continue; }
    if (line.startsWith("data:")) { const value = line.slice(5); data.push(value.startsWith(" ") ? value.slice(1) : value); }
  }
  return { event, data };
}

/**
 * Error bodies are the `{code, message, details}` envelope; a few routes still
 * use FastAPI's `{detail}`. Request validation failures put the field errors in
 * `details.errors`, which are the useful part, so they are summarized into the message.
 */
function apiErrorFrom(status: number, parsed: unknown): ApiError {
  const detail = isRecord(parsed) ? parsed.detail : undefined;
  let message = isRecord(detail) && typeof detail.message === "string" ? detail.message
    : isRecord(parsed) && typeof parsed.message === "string" ? parsed.message
    : typeof detail === "string" ? detail : `API returned HTTP ${status}`;
  const fieldErrors = isRecord(parsed) && isRecord(parsed.details) && Array.isArray(parsed.details.errors) ? parsed.details.errors
    : Array.isArray(detail) ? detail : [];
  const summary = fieldErrors.flatMap(formatFieldError).slice(0, 3);
  if (summary.length) message = `${message === `API returned HTTP ${status}` ? "request validation failed" : message}: ${summary.join("; ")}`;
  return new ApiError(status, message, parsed);
}

function formatFieldError(error: unknown): string[] {
  if (!isRecord(error) || typeof error.msg !== "string") return [];
  const location = Array.isArray(error.loc) ? error.loc.filter(part => typeof part === "string" || typeof part === "number").join(".") : "";
  return [location ? `${location}: ${error.msg}` : error.msg];
}

function safeJson(value: string): unknown { try { return JSON.parse(value); } catch { return value; } }
function isRecord(value: unknown): value is Record<string, unknown> { return typeof value === "object" && value !== null && !Array.isArray(value); }
