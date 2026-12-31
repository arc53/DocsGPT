// The browser tests of visuals. They need no database, no Redis and no worker:
// only the page a visual runs in and the app's code that talks to it. So they
// have a config of their own that starts just the API and Vite.

import { existsSync, mkdirSync } from 'node:fs';
import path from 'node:path';

import { defineConfig, devices } from '@playwright/test';

import { API_PORT, APP_PORT, APP_URL } from './visuals/ports.js';

const ROOT = path.resolve(import.meta.dirname, '../..');
const VENV_PYTHON = path.join(ROOT, '.venv/bin/python');
const HOME = path.join(ROOT, '.e2e-tmp/visuals'); // so no .env is read
const NOWHERE = 'redis://127.0.0.1:1/0';
mkdirSync(HOME, { recursive: true });

export default defineConfig({
  testDir: './visuals',
  outputDir: './test-results/visuals',
  fullyParallel: true,
  workers: 2,
  timeout: 60_000,
  reporter: 'list',
  use: { baseURL: APP_URL, viewport: { width: 1000, height: 800 } },
  projects: [
    {
      name: 'chromium',
      // The whole browser, not the headless shell: that one runs a sandboxed
      // frame in the process of its page, which Chrome does not.
      use: { ...devices['Desktop Chrome'], channel: 'chromium' },
    },
    {
      name: 'firefox',
      use: {
        ...devices['Desktop Firefox'],
        launchOptions: {
          // Playwright switches these off, and with them the ways out they
          // are. Here they are as in a Firefox of a reader.
          firefoxUserPrefs: {
            'network.dns.disablePrefetch': false,
            'network.dns.disablePrefetchFromHTTPS': false,
            'network.http.speculative-parallel-limit': 20,
            'network.preconnect': true,
            'network.prefetch-next': true,
            'media.peerconnection.enabled': true,
            'media.peerconnection.ice.loopback': true,
          },
        },
      },
    },
    { name: 'webkit', use: { ...devices['Desktop Safari'] } },
  ].map((project) => ({
    ...project,
    use: { ...project.use, viewport: { width: 1000, height: 800 } },
  })),
  webServer: [
    {
      command: `${existsSync(VENV_PYTHON) ? VENV_PYTHON : 'python3'} -m uvicorn docsgpt.asgi:asgi_app --port ${API_PORT}`,
      cwd: ROOT,
      url: `http://127.0.0.1:${API_PORT}/api/visual`,
      timeout: 60_000,
      env: {
        DOCSGPT_HOME: HOME,
        POSTGRES_URI: '',
        AUTO_CREATE_DB: 'false',
        AUTO_MIGRATE: 'false',
        AUTO_VECTOR_SCHEMA: 'false',
        CELERY_BROKER_URL: NOWHERE,
        CELERY_RESULT_BACKEND: NOWHERE,
        CACHE_REDIS_URL: NOWHERE,
      },
    },
    {
      command: `npx vite --host 127.0.0.1 --port ${APP_PORT} --strictPort`,
      cwd: path.join(ROOT, 'frontend'),
      url: APP_URL,
      env: { VITE_API_HOST: `http://127.0.0.1:${API_PORT}` },
    },
  ],
});
