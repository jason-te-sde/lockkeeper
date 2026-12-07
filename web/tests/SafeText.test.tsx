import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { SafeText } from "@/components/SafeText";
import { PROJECTS, SITE } from "./fixtures";

describe("SafeText", () => {
  it("links only allowlisted issue keys and kb refs", () => {
    const text =
      "see https://evil.example/x and ![img](https://evil.example/p.png) and WEB-3 and kb/labels.md#browser";
    const { container } = render(<SafeText text={text} siteUrl={SITE} projects={PROJECTS} />);
    const anchors = Array.from(container.querySelectorAll("a"));
    expect(anchors.map((a) => a.getAttribute("href"))).toEqual([
      "https://mock.atlassian.net/browse/WEB-3",
      "/kb/labels.md#browser",
    ]);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toContain("https://evil.example/x");
    expect(container.textContent).toContain("![img](https://evil.example/p.png)");
  });

  it("links a site browse URL for an allowed project", () => {
    const { container } = render(
      <SafeText text={`done: ${SITE}/browse/API-12.`} siteUrl={SITE} projects={PROJECTS} />,
    );
    const a = container.querySelector("a");
    expect(a?.getAttribute("href")).toBe("https://mock.atlassian.net/browse/API-12");
  });

  it("does not link keys of other projects or look-alike hosts", () => {
    const text = "HR-1 and https://evil.example/browse/WEB-3 and xWEB-3 and WEB-3x";
    const { container } = render(<SafeText text={text} siteUrl={SITE} projects={PROJECTS} />);
    expect(container.querySelectorAll("a")).toHaveLength(0);
  });

  it("does not link a kb ref with a path or bad name", () => {
    const text = "kb/../secret.md#x and kb/Labels.md#x";
    const { container } = render(<SafeText text={text} siteUrl={SITE} projects={PROJECTS} />);
    expect(container.querySelectorAll("a")).toHaveLength(0);
  });

  it("renders markup literally", () => {
    const text = "<script>alert(1)</script> <b>bold</b>";
    const { container } = render(<SafeText text={text} siteUrl={SITE} projects={PROJECTS} />);
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(container.textContent).toBe(text);
  });

  it("shows plain text unchanged when there is nothing to link", () => {
    render(<SafeText text="nothing here" siteUrl={SITE} projects={PROJECTS} />);
    expect(screen.getByText("nothing here")).toBeInTheDocument();
  });

  it("links a key of a project whose configured key has an underscore", () => {
    const { container } = render(
      <SafeText text="see MY_APP-12 now" siteUrl={SITE} projects={["MY_APP"]} />,
    );
    expect(container.querySelector("a")?.getAttribute("href")).toBe(
      "https://mock.atlassian.net/browse/MY_APP-12",
    );
  });
});
