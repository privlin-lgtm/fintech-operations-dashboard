import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig, devices } from '@playwright/test'

const frontendDir = path.dirname(fileURLToPath(import.meta.url))
const projectRoot = path.resolve(frontendDir, '..')
const backendDir = path.join(projectRoot, 'backend')

const pythonBin =
  process.platform === 'win32'
    ? path.join(backendDir, '.venv', 'Scripts', 'python.exe')
    : path.join(backendDir, '.venv', 'bin', 'python')

// Keep in step with e2e/global-setup.ts: E2E_SEED=demo points the backend at
// the demo database the screenshot capture runs against.
const e2eDatabaseUrl =
  process.env.E2E_DATABASE_URL ??
  (process.env.E2E_SEED === 'demo'
    ? 'postgresql+asyncpg://postgres:postgres@localhost:5432/fintech_ops_demo'
    : 'postgresql+asyncpg://postgres:postgres@localhost:5432/fintech_ops_e2e')

export default defineConfig({
  testDir: './e2e/tests',
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 2 : 0,
  workers: 1,
  reporter: [['list'], ['html', { open: 'never' }]],
  timeout: 60_000,
  expect: { timeout: 10_000 },
  globalSetup: './e2e/global-setup.ts',
  use: {
    baseURL: process.env.E2E_BASE_URL ?? 'http://localhost:5173',
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: [
    {
      command: `"${pythonBin}" -m uvicorn app.main:app --host 127.0.0.1 --port 8000`,
      cwd: backendDir,
      url: 'http://127.0.0.1:8000/health',
      // Never reuse a backend that is already running: it would be on its own
      // database, not the one global-setup seeds. The run stops with an error
      // if port 8000 is taken.
      reuseExistingServer: false,
      env: {
        ...process.env,
        DATABASE_URL: e2eDatabaseUrl,
        DEBUG: 'true',
        APP_ENV: 'development',
        JWT_SECRET_KEY: process.env.JWT_SECRET_KEY ?? 'e2e-test-secret-key-minimum-32-characters',
        // Every test signs in fresh from one IP, so the default 10/minute login
        // limit trips once the suite has more than ~10 tests. The limit
        // only changes for this local test server; the app default stays 10/minute.
        LOGIN_RATE_LIMIT: process.env.LOGIN_RATE_LIMIT ?? '200/minute',
      },
    },
    {
      command: 'npm run dev -- --host 127.0.0.1 --port 5173',
      cwd: frontendDir,
      url: 'http://127.0.0.1:5173',
      reuseExistingServer: !process.env.CI,
    },
  ],
})
