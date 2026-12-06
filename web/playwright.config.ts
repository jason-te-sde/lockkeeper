import { defineConfig } from "@playwright/test";

const HEX = "ab".repeat(32);

export default defineConfig({
  testDir: "./e2e",
  timeout: 60_000,
  fullyParallel: false,
  workers: 1,
  reporter: "list",
  use: { baseURL: "http://localhost:3700", trace: "retain-on-failure" },
  webServer: [
    {
      command:
        "uv run lockkeeper serve --config lockkeeper.example.toml --mock-fixture eval/fixtures/base.yaml --scripted-demo",
      cwd: "..",
      url: "http://127.0.0.1:8700/api/me",
      env: { LOCKKEEPER_BINDING_KEY: HEX, LOCKKEEPER_SESSION_SECRET: HEX },
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      command: "npm run dev",
      url: "http://localhost:3700/login",
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
