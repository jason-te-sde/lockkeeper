import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";

const ROOT = resolve(__dirname, "..");
const SKIP = new Set(["node_modules", ".next", "test-results", "playwright-report"]);
const FORBIDDEN = ["dangerously", "SetInnerHTML"].join("");

function sources(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    if (SKIP.has(name)) continue;
    const path = join(dir, name);
    if (statSync(path).isDirectory()) out.push(...sources(path));
    else if (/\.(ts|tsx|js|jsx|mjs)$/.test(name) && !path.endsWith("no-raw-html.test.ts")) {
      out.push(path);
    }
  }
  return out;
}

describe("web sources", () => {
  it("never inject raw HTML", () => {
    const files = sources(ROOT);
    expect(files.length).toBeGreaterThan(5);
    const offenders = files.filter((f) => readFileSync(f, "utf8").includes(FORBIDDEN));
    expect(offenders).toEqual([]);
  });
});
