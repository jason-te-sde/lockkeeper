import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Timeline } from "@/components/Timeline";
import { PROJECTS, SITE } from "./fixtures";

describe("Timeline", () => {
  it("renders a notice's kind and text as plain text with safe links only", () => {
    const { container } = render(
      <Timeline
        entries={[
          { at: 1, label: "received", text: null },
          {
            at: 2,
            label: "authorization_refused",
            text: "<img src=x onerror=alert(1)> see WEB-3 and https://evil.example/x",
          },
        ]}
        siteUrl={SITE}
        projects={PROJECTS}
      />,
    );
    expect(screen.getByText(/authorization_refused/)).toBeTruthy();
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
    const hrefs = Array.from(container.querySelectorAll("a")).map((a) => a.getAttribute("href"));
    expect(hrefs).toEqual(["https://mock.atlassian.net/browse/WEB-3"]);
  });
});
