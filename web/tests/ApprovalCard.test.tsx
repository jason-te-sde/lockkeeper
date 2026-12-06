import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ApprovalCard } from "@/components/ApprovalCard";
import { PROJECTS, SITE, action, view } from "./fixtures";

function renderCard(v = view(), onDecide = vi.fn().mockResolvedValue(undefined)) {
  render(<ApprovalCard view={v} siteUrl={SITE} projects={PROJECTS} onDecide={onDecide} />);
  return onDecide;
}

describe("ApprovalCard", () => {
  it("shows the tool, target, versions and diff", () => {
    renderCard();
    expect(screen.getByText("update_fields")).toBeInTheDocument();
    expect(screen.getByText(/Version at proposal: v1/)).toBeInTheDocument();
    expect(screen.getByText(/Current: v1/)).toBeInTheDocument();
    expect(screen.getByRole("row", { name: /priority/ })).toBeInTheDocument();
  });

  it("shows the policy and eligible approvers", () => {
    renderCard(view({ policy: "lead", eligible: ["lee", "riya"] }));
    expect(screen.getByText("Needs approval from: lee, riya")).toBeInTheDocument();
  });

  it("keeps Reject disabled until a reason is typed", () => {
    const onDecide = renderCard();
    const reject = screen.getByRole("button", { name: "Reject" });
    expect(reject).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Reason"), { target: { value: "wrong issue" } });
    expect(reject).toBeEnabled();
    fireEvent.click(reject);
    expect(onDecide).toHaveBeenCalledWith({ decision: "reject", reason: "wrong issue" });
  });

  it("hides Approve with edits when the viewer cannot edit", () => {
    renderCard(view({ can_edit: false }));
    expect(screen.queryByRole("button", { name: "Approve with edits" })).toBeNull();
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
  });

  it("shows the stale warning and blocks approval", () => {
    renderCard(view({ plan: [action({ stale: true, current_version: "v2" })] }));
    expect(screen.getByText("Changed since proposed. Reload before approving.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
  });

  it("does not show the stale warning for a fresh plan", () => {
    renderCard();
    expect(screen.queryByText(/Changed since proposed/)).toBeNull();
  });

  it("approves with no edits", async () => {
    const onDecide = renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(onDecide).toHaveBeenCalledWith({ decision: "approve" }));
  });

  it("sends the full args of an edited action", async () => {
    const onDecide = renderCard();
    fireEvent.click(screen.getByRole("button", { name: "Approve with edits" }));
    fireEvent.change(screen.getByLabelText("priority"), { target: { value: "High" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit edits" }));
    await waitFor(() =>
      expect(onDecide).toHaveBeenCalledWith({
        decision: "approve",
        modified: [{ index: 0, args: { key: "WEB-3", priority: "High" } }],
      }),
    );
  });

  it("edits a list argument as comma-separated text", async () => {
    const onDecide = renderCard(
      view({
        plan: [
          action({
            args: { key: "WEB-3", labels_add: ["ui"] },
            diff: [{ field: "labels", before: "auth", after: "auth, ui" }],
          }),
        ],
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Approve with edits" }));
    fireEvent.change(screen.getByLabelText("labels_add"), { target: { value: "ui, a11y" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit edits" }));
    await waitFor(() =>
      expect(onDecide).toHaveBeenCalledWith({
        decision: "approve",
        modified: [{ index: 0, args: { key: "WEB-3", labels_add: ["ui", "a11y"] } }],
      }),
    );
  });

  it("shows no action buttons to a viewer who cannot decide", () => {
    renderCard(view({ can_approve: false, can_edit: false, can_reject: false }));
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
  });
});
