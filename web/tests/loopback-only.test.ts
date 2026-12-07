import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

const pkg = JSON.parse(readFileSync("package.json", "utf8")) as {
  scripts: Record<string, string>;
};

describe("the web app binds to loopback only", () => {
  it.each(["dev", "start"])("%s passes --hostname 127.0.0.1", (name) => {
    expect(pkg.scripts[name]).toContain("--hostname 127.0.0.1");
  });
});
