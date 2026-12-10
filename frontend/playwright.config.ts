import { existsSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { defineConfig, devices } from '@playwright/test';

const externalBaseURL = process.env.FACTORY_E2E_BASE_URL;
const port = Number(process.env.FACTORY_E2E_PORT ?? '8082');
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  throw new Error('FACTORY_E2E_PORT must be a valid port number.');
}
const baseURL = externalBaseURL ?? `http://127.0.0.1:${port}`;
const password = process.env.FACTORY_E2E_PASSWORD ?? 'factory-browser-test-password';
const browserExecutable = process.env.FACTORY_E2E_BROWSER_EXECUTABLE;
const localPython = fileURLToPath(new URL('../.venv/bin/python', import.meta.url));
const python = process.env.FACTORY_E2E_PYTHON ?? (existsSync(localPython) ? localPython : 'python3');
const server = fileURLToPath(new URL('../scripts/browser-test-server.py', import.meta.url));
const quote = (value: string) => `'${value.replaceAll("'", "'\\''")}'`;

export default defineConfig({
  testDir: './e2e',
  outputDir: './test-results',
  fullyParallel: false,
  workers: 1,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  reporter: 'list',
  use: {
    baseURL,
    httpCredentials: { username: 'factory', password },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    launchOptions: browserExecutable ? { executablePath: browserExecutable } : undefined,
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: externalBaseURL
    ? undefined
    : {
        command: `${quote(python)} ${quote(server)} --port ${port}`,
        url: `${baseURL}/api/bootstrap`,
        reuseExistingServer: false,
        timeout: 30_000,
        env: {
          FACTORY_E2E_PASSWORD: password,
          PYDANTIC_AI_NO_BANNER: '1',
        },
        gracefulShutdown: { signal: 'SIGTERM', timeout: 5_000 },
      },
});
