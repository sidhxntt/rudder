import { render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { ApiError } from "@/lib/api";

import {
  actionErrorText,
  BackToWorkspaceButton,
  CLONE_LABEL,
  clonePrompt,
  defaultCloneName,
} from "./top-bar";

it("never offers to clone into production, because a clone is always non-production", () => {
  expect(CLONE_LABEL).toBe("Clone environment");
  expect(CLONE_LABEL).not.toMatch(/production/i);
  expect(clonePrompt("production")).toBe(
    "Clone production into a new non-production environment named:",
  );
  expect(defaultCloneName({ name: "production", is_production: true })).toBe("staging");
  expect(defaultCloneName({ name: "staging", is_production: false })).toBe("staging-copy");
});

it("gives an environment operator a labeled path back to the workspace", () => {
  render(<BackToWorkspaceButton />);

  const link = screen.getByRole("link", { name: "Back to workspace" });
  expect(link.getAttribute("href")).toBe("/dashboard");
});

it("explains a retryable environment teardown failure instead of failing silently", () => {
  const teardown = new ApiError(
    503,
    "kubernetes_namespace_teardown_failed",
    "Kubernetes namespace teardown did not complete. Retry the delete request.",
    { retryable: true },
  );

  expect(actionErrorText(teardown)).toBe(
    "Environment teardown did not finish. It was kept; destroy it again to retry.",
  );
  expect(actionErrorText(new ApiError(409, "environment_name_taken", "Name taken"))).toBe("Name taken");
});
