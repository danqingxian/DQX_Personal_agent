import { defineConfig, devices } from "@playwright/test";

// Acceptance runs against the recording-backed mock by default. E2E_LOCAL=1 adds
// the real backend behind the Vite proxy, the same path the page takes in
// development. Start that backend first: uv run python scripts/dev.py --fresh --port 8788
const local = process.env.E2E_LOCAL === "1";

export default defineConfig({
  testDir: "e2e",
  testMatch: "*.e2e.ts",
  timeout: 60_000,
  globalTimeout: 5 * 60_000,
  workers: 1,
  reporter: [["list"]],
  use: { ...devices["Desktop Chrome"], locale: "zh-CN", trace: "retain-on-failure" },
  projects: [
    { name: "mock", testMatch: "mock.e2e.ts", use: { baseURL: "http://localhost:5175" } },
    // The phone is an iPhone, so the same checks run on WebKit.
    { name: "mock-webkit", testMatch: "mock.e2e.ts", use: { ...devices["Desktop Safari"], locale: "zh-CN", baseURL: "http://localhost:5175" } },
    ...(local ? [{ name: "local", testMatch: "local.e2e.ts", use: { baseURL: "http://localhost:5176" } }] : []),
  ],
  webServer: [
    { command: "VITE_MOCK=1 npx vite --port 5175 --strictPort --bypass-lock", url: "http://localhost:5175", reuseExistingServer: false },
    ...(local
      ? [
          { command: "DQX_API=http://localhost:8788 npx vite --port 5176 --strictPort --bypass-lock", url: "http://localhost:5176", reuseExistingServer: false },
        ]
      : []),
  ],
});
