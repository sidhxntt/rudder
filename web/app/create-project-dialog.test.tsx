import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api";

const { push, mutation } = vi.hoisted(() => ({
  push: vi.fn(),
  mutation: {
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
    error: null as unknown,
  },
}));

vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/queries", () => ({ useCreateProject: () => mutation }));

import { CreateProjectDialog } from "./create-project-dialog";

beforeEach(() => {
  push.mockReset();
  mutation.mutateAsync.mockReset();
  mutation.isError = false;
  mutation.error = null;
});

it("creates a project through POST /projects and opens it", async () => {
  mutation.mutateAsync.mockResolvedValue({ id: "project-9", name: "billing" });
  const user = userEvent.setup();
  render(<CreateProjectDialog />);

  await user.click(screen.getByRole("button", { name: "New project" }));
  expect(screen.getByRole("dialog", { name: "New project" })).toBeTruthy();
  await user.type(screen.getByRole("textbox", { name: "Project name" }), "  billing ");
  await user.click(screen.getByRole("button", { name: "Create project" }));

  expect(mutation.mutateAsync).toHaveBeenCalledWith("billing");
  expect(push).toHaveBeenCalledWith("/projects/project-9");
});

it("refuses an empty name and shows the control plane's error", async () => {
  mutation.isError = true;
  mutation.error = new ApiError(409, "conflict", "A project with that name already exists.");
  const user = userEvent.setup();
  render(<CreateProjectDialog />);

  await user.click(screen.getByRole("button", { name: "New project" }));
  expect((screen.getByRole("button", { name: "Create project" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole("alert").textContent).toBe("A project with that name already exists.");
});
