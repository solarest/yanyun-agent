import { defineConfig, devices } from '@playwright/test';

/**
 * E2E runs boot the backend in an isolated test mode (`tests/e2e/playwright_server`):
 * throwaway SQLite database, temp skill/session storage, and a scripted fake LLM, so
 * browser tests never touch backend/app.db or spend tokens.
 */
export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  expect: { timeout: 10_000 },
  // Every test shares one backend database, so runs must be serialized.
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list']],
  use: {
    baseURL: 'http://localhost:3000',
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
  },
  // Drives the locally installed Google Chrome rather than Playwright's bundled
  // Chromium, whose download stalls on this machine.
  projects: [{ name: 'chrome', use: { ...devices['Desktop Chrome'], channel: 'chrome' } }],
  webServer: [
    {
      command: '../.venv/bin/python -m tests.e2e.playwright_server',
      cwd: '../backend',
      url: 'http://localhost:8000/health',
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: 'npm run dev',
      url: 'http://localhost:3000',
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
