import { afterEach, describe, expect, it, vi } from "vitest";
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";

const launcher = vi.hoisted(() => ({ runLauncher: vi.fn() }));
const context = vi.hoisted(() => ({
  loadConfig: vi.fn().mockResolvedValue({ context: {}, credentials: {} }),
  mergeContext: vi.fn(() => ({})),
  saveConfig: vi.fn(),
}));
const prompts = vi.hoisted(() => ({
  cancel: vi.fn(),
  isCancel: vi.fn(() => false),
  select: vi.fn(),
}));
const importWizard = vi.hoisted(() => ({ runGitHubImportWizard: vi.fn() }));

vi.mock("./launcher.js", async importOriginal => ({ ...await importOriginal<typeof import("./launcher.js")>(), runLauncher: launcher.runLauncher }));
vi.mock("./context.js", async importOriginal => ({ ...await importOriginal<typeof import("./context.js")>(), ...context }));
vi.mock("@clack/prompts", () => prompts);
vi.mock("./github-import-wizard.js", () => importWizard);

import { CliCancellationError, CliUsageError, chooseInitialProject, chooseProjectEnvironment, chooseServiceForLogs, discardSession, exitCodeForError, failedReleaseMessage, humanErrorMessage, isDirectExecution, main, parseArgs, renderCliError, serviceCreateBody, toErrorEnvelope, waitForBuildLog } from "./index.js";
import { ApiClient, ApiError } from "./client.js";

const stdinTTY = Object.getOwnPropertyDescriptor(process.stdin, "isTTY");
const stdoutTTY = Object.getOwnPropertyDescriptor(process.stdout, "isTTY");
const argv = process.argv;

afterEach(() => {
  process.argv = argv;
  if (stdinTTY) Object.defineProperty(process.stdin, "isTTY", stdinTTY); else delete (process.stdin as { isTTY?: boolean }).isTTY;
  if (stdoutTTY) Object.defineProperty(process.stdout, "isTTY", stdoutTTY); else delete (process.stdout as { isTTY?: boolean }).isTTY;
  vi.restoreAllMocks();
  vi.useRealTimers();
  prompts.select.mockReset();
  prompts.cancel.mockReset();
  prompts.isCancel.mockReset().mockReturnValue(false);
  launcher.runLauncher.mockReset();
  context.saveConfig.mockReset();
  importWizard.runGitHubImportWizard.mockReset();
});

describe("main", () => {
  it("keeps known boolean flags from consuming a command token in any position", () => {
    expect(parseArgs(["--json", "status", "--follow", "--build", "--no-interactive"])).toEqual({
      args: ["status"],
      flags: { json: true, follow: true, build: true, "no-interactive": true },
    });
    expect(parseArgs(["status", "--json", "--runtime", "--yes"])).toEqual({
      args: ["status"],
      flags: { json: true, runtime: true, yes: true },
    });
  });

  it("maps usage and cancellation to the documented process statuses", () => {
    expect(exitCodeForError(new CliUsageError("Missing service."))).toBe(2);
    expect(exitCodeForError(new CliCancellationError())).toBe(130);
    expect(exitCodeForError(new Error("network failed"))).toBe(1);
  });

  it("serializes every JSON-mode error as one parseable envelope", () => {
    expect(toErrorEnvelope(new CliUsageError("Missing service."))).toEqual({
      code: "usage",
      message: "Missing service.",
      details: {},
    });
  });

  it("writes exactly one JSON error envelope in JSON mode", () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => undefined);

    renderCliError(new CliUsageError("Missing command."), true);

    expect(error).toHaveBeenCalledOnce();
    expect(JSON.parse(error.mock.calls[0]![0] as string)).toEqual({ code: "usage", message: "Missing command.", details: {} });
  });

  it("recognizes a symlinked bin as the direct executable", () => {
    const directory = mkdtempSync(join(tmpdir(), "rudder-cli-"));
    const moduleFile = join(directory, "package", "dist", "index.js");
    const bin = join(directory, "bin", "rudder");
    mkdirSync(join(directory, "package", "dist"), { recursive: true });
    mkdirSync(join(directory, "bin"), { recursive: true });
    writeFileSync(moduleFile, "");
    symlinkSync(moduleFile, bin);
    try {
      expect(isDirectExecution(bin, moduleFile)).toBe(true);
    } finally {
      rmSync(directory, { recursive: true, force: true });
    }
  });

  it("prints usage instead of launching when stdout is redirected", async () => {
    context.loadConfig.mockResolvedValue({ context: {}, credentials: {} });
    context.mergeContext.mockReturnValue({});
    process.argv = ["node", "rudder"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: true });
    Object.defineProperty(process.stdout, "isTTY", { configurable: true, value: false });
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(launcher.runLauncher).not.toHaveBeenCalled();
    expect(log).toHaveBeenCalledWith(expect.stringContaining("Usage: rudder"));
  });

  it("removes the old bearer token before any later protected request", async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const session = { api: new ApiClient("https://cp.example", "old-token"), credentials: { token: "old-token" } };

    discardSession(session);
    await session.api.request("GET", "/protected");

    expect(session.credentials.token).toBeUndefined();
    expect(fetcher).toHaveBeenCalledWith("https://cp.example/protected", expect.objectContaining({ headers: expect.not.objectContaining({ authorization: "Bearer old-token" }) }));
  });

  it("names a local production environment by its real name, as the web does", async () => {
    prompts.select.mockResolvedValueOnce("project-id").mockResolvedValueOnce("environment-id");
    const api = { baseUrl: "http://localhost:8000", request: vi.fn().mockResolvedValueOnce([{ id: "project-id", name: "API" }]).mockResolvedValueOnce([{ id: "environment-id", name: "production", is_production: true }]) };
    const state = { api, context: {}, credentials: { url: "http://localhost:8000" }, flags: {}, out: { json: false } };

    await expect(chooseProjectEnvironment(state as never)).resolves.toBe("Using API / production");

    expect(state.context).toEqual({ project: "project-id", environment: "environment-id" });
    expect(context.saveConfig).toHaveBeenCalledWith(state.context, state.credentials);
    expect(api.request).toHaveBeenNthCalledWith(1, "GET", "/projects");
    expect(api.request).toHaveBeenNthCalledWith(2, "GET", "/projects/project-id/environments");
  });

  it.each(["project picker", "environment picker"])("treats cancelling the %s as a CLI cancellation", async (picker) => {
    const cancelled = Symbol.for("cancel");
    prompts.isCancel.mockImplementation(((value: unknown) => value === cancelled) as never);
    prompts.select.mockResolvedValueOnce(picker === "project picker" ? cancelled : "project-id").mockResolvedValueOnce(cancelled);
    const api = {
      baseUrl: "http://localhost:8000",
      request: vi.fn()
        .mockResolvedValueOnce([{ id: "project-id", name: "API" }])
        .mockResolvedValueOnce([{ id: "environment-id", name: "production" }]),
    };
    const state = { api, context: {}, credentials: {}, flags: {}, out: { json: false } };

    await expect(chooseProjectEnvironment(state as never)).rejects.toBeInstanceOf(CliCancellationError);
    expect(exitCodeForError(new CliCancellationError())).toBe(130);
  });

  it("sets the initial context from an existing project before the launcher can open", async () => {
    prompts.select.mockResolvedValueOnce("project-id");
    const api = {
      baseUrl: "http://localhost:8000",
      request: vi.fn()
        .mockResolvedValueOnce([{ id: "project-id", name: "API" }])
        .mockResolvedValueOnce([{ id: "environment-id", name: "production", is_production: true }]),
    };
    const state = { api, context: {}, credentials: {}, flags: {}, out: { json: false } };

    await expect(chooseInitialProject(state as never)).resolves.toBe("Using API / production");

    expect(state.context).toEqual({ project: "project-id", environment: "environment-id" });
    expect(context.saveConfig).toHaveBeenCalledWith(state.context, state.credentials);
  });

  it("shows the most recently created projects first, matching the web workspace", async () => {
    prompts.select.mockResolvedValueOnce(Symbol.for("cancel"));
    prompts.isCancel.mockReturnValue(true);
    const api = {
      baseUrl: "http://localhost:8000",
      request: vi.fn().mockResolvedValueOnce([
        { id: "older", name: "older project", created_at: "2026-08-01T00:00:00Z" },
        { id: "newer", name: "newer project", created_at: "2026-08-18T00:00:00Z" },
      ]),
    };
    const state = { api, context: {}, credentials: {}, flags: {}, out: { json: false } };

    await expect(chooseInitialProject(state as never)).rejects.toBeInstanceOf(CliCancellationError);

    expect(prompts.select).toHaveBeenCalledWith(expect.objectContaining({
      options: expect.arrayContaining([
        expect.objectContaining({ value: "newer" }),
        expect.objectContaining({ value: "older" }),
      ]),
    }));
    const options = prompts.select.mock.calls[0]![0].options as Array<{ value: string }>;
    expect(options.slice(0, 2).map(option => option.value)).toEqual(["newer", "older"]);
  });

  it("uses the GitHub wizard when the operator creates a project", async () => {
    prompts.select.mockResolvedValueOnce("create-from-github");
    importWizard.runGitHubImportWizard.mockResolvedValue({ projectId: "project-id", environmentId: "environment-id" });
    const api = { baseUrl: "http://localhost:8000", request: vi.fn().mockResolvedValueOnce([]) };
    const state = { api, context: {}, credentials: {}, flags: {}, out: { json: false } };

    await expect(chooseInitialProject(state as never)).resolves.toBe("Project created from GitHub.");

    expect(importWizard.runGitHubImportWizard).toHaveBeenCalledWith({ api });
    expect(state.context).toEqual({ project: "project-id", environment: "environment-id" });
    expect(context.saveConfig).toHaveBeenCalledWith(state.context, state.credentials);
  });

  it("requires project onboarding after a new GitHub sign-in even when old context remains", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "old-project", environment: "old-environment" },
      credentials: {},
    });
    context.mergeContext.mockReturnValue({ project: "old-project", environment: "old-environment" });
    process.argv = ["node", "rudder"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: true });
    Object.defineProperty(process.stdout, "isTTY", { configurable: true, value: true });

    await main();

    expect(launcher.runLauncher).toHaveBeenCalledWith(expect.objectContaining({
      authenticated: false,
      projectSelected: false,
    }));
  });

  it("prints compact status instead of a raw API payload outside the launcher", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" });
    process.argv = ["node", "rudder", "status", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify([{ id: "service-id", name: "app" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify([{ id: "deployment-id", status: "live", commit_sha: "106b06e83c903352050942790f1b8569d9de62f7" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify([{ deployment_id: "deployment-id", status: "healthy" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ runtime: "kubernetes", target: "kind", label: "Kind", status: "verified", status_label: "Verified locally" }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher.mock.calls[3][0]).toContain("/platform/runtime");
    expect(log).toHaveBeenCalledWith(expect.stringContaining("Rudder status · 1 service"));
    expect(log).toHaveBeenCalledWith(expect.stringContaining("Runtime · Kind · Verified locally"));
    expect(log).toHaveBeenCalledWith(expect.stringContaining("1/1 release containers healthy"));
  });

  it("still prints status from a control plane that predates the runtime endpoint", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" });
    process.argv = ["node", "rudder", "status", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify([{ id: "service-id", name: "app" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify([{ id: "deployment-id", status: "live" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify([{ deployment_id: "deployment-id", status: "healthy" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(log).toHaveBeenCalledWith(expect.stringContaining("Rudder status · 1 service"));
    expect(log).not.toHaveBeenCalledWith(expect.stringContaining("Runtime ·"));
  });

  it("treats JSON mode as non-interactive before authentication", async () => {
    context.loadConfig.mockResolvedValue({ context: {}, credentials: {} });
    context.mergeContext.mockReturnValue({});
    process.argv = ["node", "rudder", "--json", "status"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: true });
    Object.defineProperty(process.stdout, "isTTY", { configurable: true, value: true });

    await expect(main()).rejects.toMatchObject({ message: expect.stringContaining("RUDDER_TOKEN") });
  });

  it("routes build logs to the selected deployment even when following", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" });
    process.argv = ["node", "rudder", "logs", "--build", "--follow", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify([{ id: "deployment-id" }]), { status: 200 }))
      .mockResolvedValueOnce(new Response("data: build line\n\n", { status: 200 }));
    vi.stubGlobal("fetch", fetcher);

    await main();

    expect(fetcher).toHaveBeenLastCalledWith("http://localhost:8000/deployments/deployment-id/build-log?follow=true", expect.anything());
  });

  it("routes runtime logs to the service when explicitly requested with follow", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" });
    process.argv = ["node", "rudder", "logs", "--runtime", "--follow", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    const fetcher = vi.fn().mockResolvedValueOnce(new Response("data: runtime line\n\n", { status: 200 }));
    vi.stubGlobal("fetch", fetcher);

    await main();

    expect(fetcher).toHaveBeenLastCalledWith("http://localhost:8000/services/00000000-0000-4000-8000-000000000003/runtime-log?follow=true", expect.anything());
  });

  it("uses the follow contract and emits structured JSON Lines for runtime logs", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" });
    process.argv = ["node", "rudder", "logs", "--runtime", "--follow", "--json"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    vi.setSystemTime(new Date("2026-08-18T09:00:00.000Z"));
    const fetcher = vi.fn().mockResolvedValueOnce(new Response("data: [ERROR] database unavailable\n\n", { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenLastCalledWith("http://localhost:8000/services/00000000-0000-4000-8000-000000000003/runtime-log?follow=true", expect.anything());
    expect(log.mock.calls.map(([line]) => JSON.parse(line as string))).toEqual([{
      timestamp: "2026-08-18T09:00:00.000Z", source: "runtime", level: "error", message: "[ERROR] database unavailable",
    }]);
  });

  it("rejects an ambiguous service name with the matching identifiers", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" });
    process.argv = ["node", "rudder", "logs", "app", "--runtime", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify([
      { id: "service-a", name: "app" }, { id: "service-b", name: "app" },
    ]), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);

    await expect(main()).rejects.toThrow("Service name app is ambiguous; use one of: service-a, service-b.");
  });

  it("rejects selecting both log sources as usage", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" });
    process.argv = ["node", "rudder", "logs", "--build", "--runtime", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });

    await expect(main()).rejects.toBeInstanceOf(CliUsageError);
  });

  it("classifies an unknown command as usage", async () => {
    context.loadConfig.mockResolvedValue({ context: {}, credentials: { token: "token" } });
    context.mergeContext.mockReturnValue({});
    process.argv = ["node", "rudder", "wat", "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });

    await expect(main()).rejects.toBeInstanceOf(CliUsageError);
  });

  it.each([
    ["rollback", "missing rollback id"],
    ["project unsupported", "invalid resource subcommand"],
    ["var set FEATURE_FLAG", "missing variable value"],
    ["advisor accept", "invalid advisor arguments"],
  ])("classifies %s as usage (%s)", async (commandLine) => {
    context.loadConfig.mockResolvedValue({
      context: {
        project: "00000000-0000-4000-8000-000000000001",
        environment: "00000000-0000-4000-8000-000000000002",
        service: "00000000-0000-4000-8000-000000000003",
      },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({
      project: "00000000-0000-4000-8000-000000000001",
      environment: "00000000-0000-4000-8000-000000000002",
      service: "00000000-0000-4000-8000-000000000003",
    });
    process.argv = ["node", "rudder", ...commandLine.split(" "), "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });

    await expect(main()).rejects.toBeInstanceOf(CliUsageError);
  });

  it("asks for a service before opening logs when none is selected", async () => {
    prompts.select.mockResolvedValueOnce("service-id");
    const api = {
      baseUrl: "http://localhost:8000",
      request: vi.fn().mockResolvedValueOnce([
        { id: "service-id", name: "app" },
        { id: "database-id", name: "postgres" },
      ]),
    };
    const state = {
      api,
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" },
      credentials: {},
      flags: {},
      out: { json: false },
    };

    await expect(chooseServiceForLogs(state as never)).resolves.toBe("service-id");

    expect(prompts.select).toHaveBeenCalledWith(expect.objectContaining({ message: "Choose a service for logs" }));
    expect((state.context as { service?: string }).service).toBe("service-id");
    expect(context.saveConfig).toHaveBeenCalledWith(state.context, state.credentials);
  });

  it("treats cancelling the service picker as a CLI cancellation", async () => {
    const cancelled = Symbol.for("cancel");
    prompts.select.mockResolvedValueOnce(cancelled);
    prompts.isCancel.mockReturnValue(true);
    const api = {
      baseUrl: "http://localhost:8000",
      request: vi.fn().mockResolvedValueOnce([{ id: "service-id", name: "app" }]),
    };
    const state = {
      api,
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002" },
      credentials: {}, flags: {}, out: { json: false },
    };

    await expect(chooseServiceForLogs(state as never)).rejects.toBeInstanceOf(CliCancellationError);
    expect(exitCodeForError(new CliCancellationError())).toBe(130);
  });

  it("keeps explicit project-picker exit as a successful return", async () => {
    prompts.select.mockResolvedValueOnce("exit");
    const api = { baseUrl: "http://localhost:8000", request: vi.fn().mockResolvedValueOnce([]) };
    const state = { api, context: {}, credentials: {}, flags: {}, out: { json: false } };

    await expect(chooseInitialProject(state as never)).resolves.toBeUndefined();
  });

  it.each([
    [["--wat"], "unknown flag"],
    [["--json=garbage", "status"], "invalid boolean"],
    [["status", "extra"], "status trailing positional"],
    [["context", "unsupported"], "unsupported context action"],
    [["logout", "extra"], "logout trailing positional"],
  ])("rejects %s as usage (%s)", async (argvParts) => {
    context.loadConfig.mockResolvedValue({ context: {}, credentials: { token: "token" } });
    context.mergeContext.mockReturnValue({});
    process.argv = ["node", "rudder", ...argvParts];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });

    await expect(main()).rejects.toBeInstanceOf(CliUsageError);
  });

  it.each([
    [["project", "create", "name", "extra"]], [["project", "get", "project-id", "extra"]],
    [["env", "create", "name", "extra"]], [["env", "clone", "environment-id", "name", "extra"]],
    [["service", "create", "name", "extra"]], [["service", "template", "postgres", "extra"]],
    [["var", "list", "extra"]], [["var", "set", "KEY", "VALUE", "extra"]], [["var", "unset", "KEY", "extra"]],
    [["deploy", "service-id", "extra"]], [["history", "service-id", "extra"]], [["logs", "service-id", "extra"]],
    [["metrics", "service-id", "extra"]], [["rollback", "deployment-id", "extra"]],
    [["operation", "list", "service-id", "extra"]], [["operation", "update", "service-id", "extra"]],
    [["import", "repositories", "installation-id", "extra"]], [["import", "branches", "installation-id", "repository", "extra"]],
    [["import", "get", "import-id", "extra"]], [["domain", "delete", "domain-id", "extra"]],
    [["advisor", "scan", "extra"]], [["advisor", "accept", "extra"]],
    [["project", "settings", "project-id"]], [["env", "settings", "environment-id"]], [["service", "settings", "service-id"]],
    [["domain", "create"]], [["domain", "settings", "domain-id"]], [["import", "preview"]], [["import", "create"]],
    [["operation", "update"]], [["operation", "request", "scale"]], [["operation", "request", "teleport", "--data", "{}"]],
    [["operation", "request"]], [["operation", "delete-schedule"]], [["advisor", "diagnose"]], [["ask"]], [["node", "show"]],
    [["service", "template", "mongodb"]], [["service", "create", "api", "--port", "http"]], [["metrics", "--window", "2h"]],
    [["deployment"]], [["operation", "update", "--data", "{}", "--if-match", "latest"]],
  ])("rejects extra positionals for documented command %j", async (argvParts: string[]) => {
    context.loadConfig.mockResolvedValue({
      context: {
        project: "00000000-0000-4000-8000-000000000001",
        environment: "00000000-0000-4000-8000-000000000002",
        service: "00000000-0000-4000-8000-000000000003",
      },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({
      project: "00000000-0000-4000-8000-000000000001",
      environment: "00000000-0000-4000-8000-000000000002",
      service: "00000000-0000-4000-8000-000000000003",
    });
    process.argv = ["node", "rudder", ...argvParts, "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);

    await expect(main()).rejects.toBeInstanceOf(CliUsageError);
    expect(fetcher).not.toHaveBeenCalled();
  });

  const selected = {
    project: "00000000-0000-4000-8000-000000000001",
    environment: "00000000-0000-4000-8000-000000000002",
    service: "00000000-0000-4000-8000-000000000003",
  };
  function useSelectedContext(argvParts: string[]): void {
    context.loadConfig.mockResolvedValue({ context: selected, credentials: { token: "token" } });
    context.mergeContext.mockReturnValue(selected);
    process.argv = ["node", "rudder", ...argvParts, "--no-interactive"];
    Object.defineProperty(process.stdin, "isTTY", { configurable: true, value: false });
  }

  it("sends the current operations version as If-Match when updating intent", async () => {
    useSelectedContext(["operation", "update", "--data", '{"replicas":2}']);
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response("[]", { status: 200, headers: { ETag: '"4"' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ version: 5 }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenNthCalledWith(1, "http://localhost:8000/services/00000000-0000-4000-8000-000000000003/operations?format=list", expect.anything());
    expect(fetcher).toHaveBeenLastCalledWith("http://localhost:8000/services/00000000-0000-4000-8000-000000000003/operations", expect.objectContaining({
      method: "PATCH", body: '{"replicas":2}', headers: expect.objectContaining({ "If-Match": '"4"' }),
    }));
  });

  it("prints each domain's control-plane URL as given, Traefik port included", async () => {
    useSelectedContext(["domain", "list", "--json"]);
    const domains = [{ id: "domain", hostname: "web.production.localhost", tls_enabled: false, url: "http://web.production.localhost:8082" }];
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(domains), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenCalledWith("http://localhost:8000/environments/00000000-0000-4000-8000-000000000002/domains", expect.anything());
    expect(JSON.parse(String(log.mock.calls[0][0]))[0].url).toBe("http://web.production.localhost:8082");
  });

  const history = [
    { id: "0bf956ba-0000-4000-8000-000000000001", status: "live", image_tag: "registry/app:a", commit_sha: "ffe1150a1b2c3d4e5f60718293a4b5c6d7e8f901", error_message: null, reason: "operations", created_at: "2026-12-21T08:10:00Z", became_live_at: "2026-12-21T08:11:00Z", pruned_at: null },
    { id: "7305c219-0000-4000-8000-000000000002", status: "superseded", image_tag: "registry/app:b", commit_sha: "9100cab2b8d1e0c4f5a6b7c8d9e0f1a2b3c4d5e6", error_message: null, reason: null, created_at: "2026-12-21T07:55:00Z", became_live_at: "2026-12-21T07:56:00Z", pruned_at: "2026-12-21T08:12:00Z" },
  ];

  it("prints deployment history as a readable table, not raw JSON", async () => {
    useSelectedContext(["history"]);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(history), { status: 200 })));
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    const printed = String(log.mock.calls[0]![0]);
    expect(printed).toMatch(/^\s+ID\s+STATUS\s+COMMIT\s+LABEL\s+CREATED\n\*\s+0bf956ba-\S+\s+live\s+ffe1150\s+operations\s+2026-12-21 08:10 UTC\n/);
    expect(printed).toMatch(/7305c219-\S+\s+superseded\s+9100cab\s+pruned/);
    expect(() => JSON.parse(printed)).toThrow();
  });

  it("keeps --json history as the API response, unchanged", async () => {
    useSelectedContext(["history", "--json"]);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response(JSON.stringify(history), { status: 200 })));
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(log.mock.calls).toHaveLength(1);
    expect(JSON.parse(String(log.mock.calls[0]![0]))).toEqual(history);
  });

  it("uses the positional NAME as the service name when --data is given", async () => {
    useSelectedContext(["service", "create", "web", "--data", '{"source_repo":null,"build_config":{"managed_image":"nginx:1.27"},"container_port":80}']);
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ id: "s-1", name: "web" }), { status: 201 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(JSON.parse((fetcher.mock.calls[0]![1] as { body: string }).body)).toEqual({ source_repo: null, build_config: { managed_image: "nginx:1.27" }, container_port: 80, name: "web" });
    expect(log).toHaveBeenCalledWith("Created service web (s-1).");
  });

  it("accepts a matching name in --data and refuses a different one before calling the API", async () => {
    expect(serviceCreateBody("web", { data: '{"name":"web"}' })).toEqual({ name: "web" });
    expect(serviceCreateBody("web", { data: "{}", repo: "acme/web", port: "3000" })).toEqual({ name: "web", source_repo: "acme/web", container_port: 3000 });
    expect(() => serviceCreateBody("web", { data: '{"name":"api"}' })).toThrow('service create got two values for name: NAME is "web" but --data has "api"');
    expect(() => serviceCreateBody("web", { data: '{"container_port":80}', port: "8080" })).toThrow(CliUsageError);
    expect(() => serviceCreateBody("web", { data: "[1]" })).toThrow("service create --data must be a JSON object.");

    useSelectedContext(["service", "create", "web", "--data", '{"name":"api"}']);
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    await expect(main()).rejects.toBeInstanceOf(CliUsageError);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("uses an explicit --if-match version without reading the current one", async () => {
    useSelectedContext(["operation", "update", "--data", '{"replicas":2}', "--if-match", "4"]);
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ version: 5 }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenCalledWith(expect.stringContaining("/operations"), expect.objectContaining({ headers: expect.objectContaining({ "If-Match": "4" }) }));
  });

  it("submits an operation request to the web panel's route with an Idempotency-Key", async () => {
    useSelectedContext(["operation", "request", "backup", "--data", '{"retention_days":7}', "--idempotency-key", "nightly-1"]);
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ id: "op", status: "pending" }), { status: 202 }));
    vi.stubGlobal("fetch", fetcher);
    vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenCalledWith("http://localhost:8000/services/00000000-0000-4000-8000-000000000003/operations/data/backups", expect.objectContaining({
      method: "POST", headers: expect.objectContaining({ "Idempotency-Key": "nightly-1" }),
    }));
  });

  it("generates an Idempotency-Key when none is given", async () => {
    useSelectedContext(["operation", "request", "scale", "--data", '{"replicas":3}']);
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ id: "op" }), { status: 202 }));
    vi.stubGlobal("fetch", fetcher);
    vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    const headers = (fetcher.mock.calls[0]![1] as { headers: Record<string, string> }).headers;
    expect(headers["Idempotency-Key"]).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("asks Rudder a read-only question about the selected environment", async () => {
    useSelectedContext(["ask", "why", "is", "api", "down?"]);
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ enabled: false, model_generated: false, message: { role: "assistant", content: "Assistant model access is disabled because OPENAI_API_KEY is not configured." } }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenCalledWith("http://localhost:8000/environments/00000000-0000-4000-8000-000000000002/assistant/messages", expect.objectContaining({ method: "POST", body: '{"message":"why is api down?"}' }));
    expect(log).toHaveBeenCalledWith("Assistant model access is disabled because OPENAI_API_KEY is not configured.");
  });

  it("fails deploy --follow when the build log ends in failure, without printing the end marker as a log line", async () => {
    useSelectedContext(["deploy", "--follow"]);
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ id: "deployment-id", status: "queued" }), { status: 202 }))
      .mockResolvedValueOnce(new Response("data: npm ERR! missing script\n\nevent: end\ndata: failed\n\n", { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ id: "deployment-id", status: "failed", image_tag: null, error_message: "docker build exited 1" }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await expect(main()).rejects.toThrow("Build failed for deployment deployment-id: docker build exited 1");

    expect(log.mock.calls.map(([line]) => line)).toEqual(["npm ERR! missing script"]);
    expect(fetcher).toHaveBeenLastCalledWith("http://localhost:8000/deployments/deployment-id", expect.objectContaining({ method: "GET" }));
  });

  it("names the deploy stage when a release fails after its image was built", async () => {
    useSelectedContext(["deploy", "--follow"]);
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ id: "deployment-id", status: "queued" }), { status: 202 }))
      .mockResolvedValueOnce(new Response("data: built registry/app:abc\n\nevent: end\ndata: failed\n\n", { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ id: "deployment-id", status: "failed", image_tag: "registry/app:abc", error_message: "health check did not pass" }), { status: 200 }));
    vi.stubGlobal("fetch", fetcher);
    vi.spyOn(console, "log").mockImplementation(() => undefined);

    const failure = main();
    await expect(failure).rejects.toThrow("Deploy failed for deployment deployment-id; the image was built but the release did not go live: health check did not pass");
    await expect(failure).rejects.not.toThrow(/Build failed/);
  });

  it("reports a live release when the log ends in success", async () => {
    useSelectedContext(["deploy", "--follow"]);
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ id: "deployment-id", status: "queued" }), { status: 202 }))
      .mockResolvedValueOnce(new Response("data: deployment is live\n\nevent: end\ndata: succeeded\n\n", { status: 200 })));
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(log.mock.calls.at(-1)?.[0]).toContain("Deployment deployment-id is live.");
  });

  it("falls back to a stage-neutral message when the deployment cannot be read", () => {
    expect(failedReleaseMessage("d", undefined)).toBe("Deployment d failed. Run `rudder deployment d` for the reason.");
    expect(failedReleaseMessage("d", { image_tag: null, error_message: null })).toBe("Build failed for deployment d.");
  });

  it("confirms env delete instead of printing the 204's null", async () => {
    useSelectedContext(["env", "delete", "00000000-0000-4000-8000-000000000009", "--yes"]);
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetcher);
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(fetcher).toHaveBeenCalledWith("http://localhost:8000/environments/00000000-0000-4000-8000-000000000009", expect.objectContaining({ method: "DELETE" }));
    const printed = log.mock.calls.map(([line]) => String(line));
    expect(printed).not.toContain("null");
    expect(printed.at(-1)).toContain("Deleted environment 00000000-0000-4000-8000-000000000009.");
  });

  it("prints one JSON record for a delete in --json mode", async () => {
    useSelectedContext(["env", "delete", "00000000-0000-4000-8000-000000000009", "--json", "--yes"]);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response(null, { status: 204 })));
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await main();

    expect(log.mock.calls.map(([line]) => JSON.parse(String(line)))).toEqual([
      { deleted: true, kind: "environment", id: "00000000-0000-4000-8000-000000000009" },
    ]);
  });

  it("explains a Kubernetes release refusal in the server's words", () => {
    const message = "A GitHub-imported service in this environment already uses the Kubernetes name 'worker'.";
    const refusal = new ApiError(422, message, {
      code: "kubernetes_service_name_conflict",
      message,
      details: { runtime: "kubernetes" },
    });

    expect(humanErrorMessage(refusal)).toBe(`Not deployable on the Kubernetes runtime. ${message}`);
    expect(toErrorEnvelope(refusal).code).toBe("kubernetes_service_name_conflict");
  });

  it("points an older control plane's import-only refusal at an upgrade or a GitHub import", () => {
    const refusal = new ApiError(422, "The Kubernetes runtime deploys GitHub-imported service graphs only.", {
      code: "kubernetes_requires_import",
      message: "The Kubernetes runtime deploys GitHub-imported service graphs only.",
      details: { runtime: "kubernetes" },
    });

    expect(humanErrorMessage(refusal)).toBe(
      'Not deployable on the Kubernetes runtime. The Kubernetes runtime deploys GitHub-imported service graphs only. Upgrade the control plane, or in the terminal run `rudder` and choose "Create new from GitHub" to import the repository.',
    );
  });

  it("adds a sign-in hint to 401 responses in human output", () => {
    expect(humanErrorMessage(new ApiError(401, "Invalid or expired token"))).toBe("Invalid or expired token Run `rudder login`, or set a valid RUDDER_TOKEN for automation.");
    expect(humanErrorMessage(new ApiError(422, "Restore is not available."))).toBe("Restore is not available.");
  });

  it("waits for a fresh deployment's build log instead of failing on the first 404", async () => {
    const api = { request: vi.fn().mockResolvedValue({ id: "d", status: "queued" }) };
    const attach = vi.fn().mockRejectedValueOnce(new ApiError(404, "No build log for deployment d")).mockResolvedValueOnce("attached");
    const wait = vi.fn().mockResolvedValue(undefined);

    await expect(waitForBuildLog(api, "d", attach, { wait })).resolves.toBe("attached");
    expect(api.request).toHaveBeenCalledWith("GET", "/deployments/d");
    expect(wait).toHaveBeenCalledOnce();
  });

  it("stops waiting for a build log when the deployment already failed", async () => {
    const api = { request: vi.fn().mockResolvedValue({ id: "d", status: "failed", error_message: "no source_repo" }) };
    const attach = vi.fn().mockRejectedValue(new ApiError(404, "No build log for deployment d"));

    await expect(waitForBuildLog(api, "d", attach, { wait: vi.fn() })).rejects.toThrow("Deployment d failed before producing a build log: no source_repo");
  });

  it("gives up on a missing build log after the timeout", async () => {
    let clock = 0;
    const api = { request: vi.fn().mockResolvedValue({ id: "d", status: "queued" }) };
    const attach = vi.fn().mockRejectedValue(new ApiError(404, "No build log for deployment d"));

    await expect(waitForBuildLog(api, "d", attach, { wait: async () => { clock += 60_000; }, now: () => clock, timeoutMs: 120_000 })).rejects.toMatchObject({ status: 404 });
    expect(attach).toHaveBeenCalledTimes(3);
  });

  it("emits one stream-compatible JSON error record when logs fail after output begins", async () => {
    context.loadConfig.mockResolvedValue({
      context: { project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" },
      credentials: { token: "token" },
    });
    context.mergeContext.mockReturnValue({ project: "00000000-0000-4000-8000-000000000001", environment: "00000000-0000-4000-8000-000000000002", service: "00000000-0000-4000-8000-000000000003" });
    process.argv = ["node", "rudder", "logs", "--json", "--runtime"];
    let pulls = 0;
    const stream = new ReadableStream<Uint8Array>({
      pull(controller) {
        pulls += 1;
        if (pulls === 1) controller.enqueue(new TextEncoder().encode("data: first line\n\n"));
        else controller.error(new Error("stream disconnected"));
      },
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(stream, { status: 200 })));
    const log = vi.spyOn(console, "log").mockImplementation(() => undefined);

    await expect(main()).rejects.toThrow("stream disconnected");

    expect(log.mock.calls.map(([line]) => JSON.parse(line as string))).toEqual([
      expect.objectContaining({ source: "runtime", level: "info", message: "first line" }),
      { error: { code: "runtime_error", message: "stream disconnected", details: {} } },
    ]);
  });
});
