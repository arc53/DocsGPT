# DocsGPT E2E Tests

End-to-end tests for DocsGPT, driven by Playwright against the full native
dev stack (the ASGI API under uvicorn + Celery + Vite + a mock LLM stub), backed by a disposable
`docsgpt_e2e` Postgres database.

This is an isolated Node workspace. It has its own `package.json` so
Playwright never ends up in the frontend app bundle.

## Quick start

```bash
# 1. Install JS deps (first time only).
npm install

# 2. Install the Chromium browser Playwright will drive (first time only).
npm run e2e:install

# 3. Bake the Postgres template DB (one-time, idempotent).
../../scripts/e2e/bake_template.sh

# 4. Run the whole suite: boots services, runs tests, tears down.
npm run e2e
```

## Interactive development

When iterating on a spec you want the services up across many runs:

```bash
npm run e2e:up    # boot the API + Celery + Vite + mock LLM, leave them running
npm run e2e:ui    # open Playwright UI against the running stack
npm run e2e:down  # tear down when done
```

## Visuals

`visuals/` tests the sandboxed frame that visuals run in, in Chromium, Firefox
and WebKit. It needs no Postgres, Redis or worker: its config starts only the
API (port 7098) and Vite (port 5178).

```bash
npm run e2e:visuals:install   # the three browsers, first time only
npm run e2e:visuals
npm run e2e:visuals -- --project firefox messages
```

Run it after every change to `docsgpt/visuals/` or to
`frontend/src/conversation/visual*.ts`. CI runs it then too
(`.github/workflows/visuals.yml`), the only browser tests it runs.
`ways-out.ts` lists the ways a page could send data out. When you find a new
one, add it there first and see the test fail.

## Reports

After a run, view the HTML report:

```bash
npm run e2e:report
```

Traces, screenshots, and videos for failed tests land under `test-results/`.
Trace is captured `on-first-retry` (the first attempt runs clean; the retry
records for debugging).

The tests of visuals only print their results: no HTML report, traces or videos.

## Structure

- `specs/` — test files, grouped by tier (`auth/`, `tier-a/`, `tier-b/`, `tier-c/`).
- `visuals/` — the browser tests of visuals, with a config of their own
  (`playwright.visuals.config.ts`).
- `helpers/` — shared TypeScript helpers: `auth.ts`, `db.ts`, `reset.ts`,
  `api.ts`. Imported via the `@helpers/*` path alias.
- `fixtures/` — static fixture documents (PDFs, markdown, text) used by
  upload specs. Body content must be deterministic — no dates, UUIDs, or
  random tokens.

