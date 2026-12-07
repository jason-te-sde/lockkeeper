import { describe, expect, it } from "vitest";

import { isKbFile, sections, slug } from "@/lib/kb";

describe("kb", () => {
  it("slugs headings like the API does", () => {
    expect(slug("Browser bugs: Safari & Firefox")).toBe("browser-bugs-safari-firefox");
    expect(slug("  UI  ")).toBe("ui");
  });

  it("splits a file into ## sections and ignores the rest", () => {
    const src = "> note\n\n# Labels\n\n## ui\n\nLayout.\nMore.\n\n## browser\n\nName it.\n";
    expect(sections(src)).toEqual([
      { title: "ui", id: "ui", body: "Layout.\nMore." },
      { title: "browser", id: "browser", body: "Name it." },
    ]);
  });

  it("accepts only plain lowercase markdown file names", () => {
    expect(isKbFile("labels.md")).toBe(true);
    expect(isKbFile("definition-of-done.md")).toBe(true);
    for (const bad of ["../x.md", "a/b.md", "Labels.md", "labels.txt", "labels.md\n", ".md"]) {
      expect(isKbFile(bad)).toBe(false);
    }
  });
});
