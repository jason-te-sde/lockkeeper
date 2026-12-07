import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { DiffTable } from "@/components/DiffTable";

describe("DiffTable", () => {
  it("shows before and after for each field", () => {
    render(<DiffTable diff={[{ field: "priority", before: "Medium", after: "Highest" }]} />);
    const row = screen.getByRole("row", { name: /priority/ });
    expect(within(row).getByText("Medium")).toBeInTheDocument();
    expect(within(row).getByText("Highest")).toBeInTheDocument();
    expect(row.textContent).toContain("→");
  });

  it("shows (none) for a null side", () => {
    render(<DiffTable diff={[{ field: "duedate", before: null, after: "2026-12-31" }]} />);
    const row = screen.getByRole("row", { name: /duedate/ });
    expect(within(row).getByText("(none)")).toBeInTheDocument();
    expect(within(row).getByText("2026-12-31")).toBeInTheDocument();
  });

  it("says so when nothing changes", () => {
    render(<DiffTable diff={[]} />);
    expect(screen.getByText("No field changes.")).toBeInTheDocument();
  });
});
