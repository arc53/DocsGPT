// The browser tests of the frame that Word, Excel, PowerPoint and PDF files are
// shown in. Like those of the visuals they need only the API and Vite.

import { mkdirSync } from 'node:fs';
import path from 'node:path';

import { defineConfig } from '@playwright/test';

import { API_PORT, APP_PORT, APP_URL } from './file-viewer/ports.js';
import visuals from './playwright.visuals.config.js';

const HOME = path.resolve(import.meta.dirname, '../../.e2e-tmp/file-viewer');
mkdirSync(HOME, { recursive: true });

const [api, app] = [visuals.webServer ?? []].flat();

export default defineConfig({
  ...visuals,
  testDir: './file-viewer',
  outputDir: './test-results/file-viewer',
  timeout: 90_000,
  use: { ...visuals.use, baseURL: APP_URL },
  webServer: [
    {
      ...api,
      command: api.command.replace(/--port \d+/, `--port ${API_PORT}`),
      url: `http://127.0.0.1:${API_PORT}/api/file-viewer`,
      env: { ...api.env, DOCSGPT_HOME: HOME },
    },
    {
      ...app,
      command: app.command.replace(/--port \d+/, `--port ${APP_PORT}`),
      url: APP_URL,
      env: { ...app.env, VITE_API_HOST: `http://127.0.0.1:${API_PORT}` },
    },
  ],
});
