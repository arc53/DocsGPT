# AGENTS.md

- Read `CONTRIBUTING.md` before making non-trivial changes.
- For day-to-day development and feature work, follow the development-environment workflow rather than defaulting to `setup.sh` / `setup.ps1`.
- Avoid using the setup scripts during normal feature work unless the user explicitly asks for them. Users configure `.env` usually.
- Try to follow red/green TDD

### Check existing dev prerequisites first

For feature work, do **not** assume the environment needs to be recreated.

- Check whether the user already has a Python virtual environment such as `venv/` or `.venv/`.
- Check whether Postgres is already running and reachable via `POSTGRES_URI` (the canonical user-data store).
- Check whether Redis is already running.
- Reuse what is already working. Do not stop or recreate Postgres, Redis, or the Python environment unless the task is environment setup or troubleshooting.

> MongoDB is **not** required for the default install. It is only needed if
> the user opts into the Mongo vector-store backend (`VECTOR_STORE=mongodb`)
> or is running the one-shot `scripts/db/backfill.py` to migrate existing
> user data from the legacy Mongo-based install. `pymongo` is the `mongodb`
> extra: `uv sync --extra mongodb` (pip: `pip install -r docsgpt/requirements-mongodb.txt`).
> The Elasticsearch store's client is the `elasticsearch` extra the same way.
> The vector store needs Atlas `$vectorSearch`, not a plain `mongo` container.

## Normal local development commands

Use these commands once the dev prerequisites above are satisfied.

### Backend

```bash
uv sync                    # deps from uv.lock + the dev group (test tools, ruff) + docsgpt itself, editable
source .venv/bin/activate  # macOS/Linux
# pip instead: pip install -r tests/requirements.txt && pip install -e .   (core + docling + test tools)
# Optional extras (not installed by default); name every extra you want, `uv sync` removes the others:
# uv sync --extra docling   # docling parser engine (OCR backend, structured output)
# uv sync --extra milvus    # VECTOR_STORE=milvus (also: --extra elasticsearch, --extra mongodb)
# pip: pip install -r docsgpt/requirements-docling.txt (or requirements-milvus.txt); each file = core + the extra.
# `uv pip install -r docsgpt/requirements-docling.txt` needs UV_INDEX_STRATEGY=unsafe-best-match
# (the file adds the PyTorch CPU index; prefer `uv sync --extra docling`).
```

Python 3.12 (`requires-python >=3.12`; CI runs 3.12; `.python-versions` pins uv to it, and a local
`.python-version` (gitignored), `UV_PYTHON=3.13` or `--python 3.13` overrides it). A dev `.env` starts from
`cp .env-template .env` and needs at least `POSTGRES_URI` and `INTERNAL_KEY`
(see `docs/content/Deploying/Development-Environment.mdx`).

The backend is also an installable package (`pyproject.toml`, hatchling).
`uv sync` (or `pip install -e .`) installs it editable and puts a `docsgpt` command on PATH;
`python -m docsgpt <command>` works without that step. The quickest dev loop is
`docsgpt dev`: it runs the API and the worker (with beat) from the checkout, both
reloading on save, in one terminal; `--ui` adds the Vite dev server and
`--mock-llm` runs `scripts/mock_llm.py` so no provider key is needed.
`docsgpt doctor` checks PostgreSQL (reachable, schema current), Redis, the model
provider and the API port; run it first when something does not start.
Other commands: `docsgpt api --reload`, `docsgpt worker`, `docsgpt beat`, `docsgpt migrate`,
`docsgpt grant-admin`, `docsgpt prefetch-models`, `docsgpt verify-offline`. Runtime data (`.env`,
`inputs/`, `indexes/`) lives in the checkout by default; `DOCSGPT_HOME` moves
that data home, and `DOCSGPT_ENV_FILE` selects only the `.env` file (see
`docsgpt/core/paths.py`). `bash scripts/build_frontend.sh` builds the web UI
into `docsgpt/static` (gitignored); the API serves it when present
(`docsgpt/ui.py`, switch `SERVE_UI`), and the package workflows run the script
before `uv build` so the wheel ships it.

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`; the
`docsgpt/requirements*.txt` files are exported from the lock. To add or
bump a package: edit `pyproject.toml`, run `uv lock`, then
`bash scripts/export_requirements.sh` (CI fails if the exports are stale).
Never edit the requirements files by hand.

Run the API. For local dev, prefer the ASGI entrypoint under uvicorn — it
serves the **whole** app, matches production, and hot-reloads:

```bash
uvicorn docsgpt.asgi:asgi_app --host 0.0.0.0 --port 7091 --reload
```

`flask --app docsgpt/app.py run --host=0.0.0.0 --port=7091` is a faster
inner loop (quick startup, the Werkzeug interactive debugger), but it serves
**only** the WSGI Flask app and omits the routes mounted on the ASGI shell
in `docsgpt/asgi.py`:

- the `/mcp` FastMCP endpoint,
- the chat reconnect reader `GET /api/messages/<id>/events`,
- the notification stream `GET /api/events`,
- the remote-device command stream `GET /api/devices/sessions/<id>/events`,
- artifact downloads `GET /api/artifacts/<id>/download`, and
- a workflow run's file downloads `GET /api/workflow_runs/<run_id>/artifacts/<artifact_id>/download`.

These are native-async Starlette routes because they hold a response open
for a long time; on Flask each would pin a WSGI threadpool slot. Under
`flask run` those paths 404: chat still works (`POST /stream` is a Flask
route), but live notifications, stream auto-resume, paired devices and
artifact downloads don't. Use `flask run` only when you don't need them.
`docsgpt api` and `docsgpt dev` serve the ASGI app. The user-facing copy of
this list is the "ASGI-only features" section of
`docs/content/Deploying/Development-Environment.mdx`; keep the two in step.

Production uses `gunicorn -k docsgpt.gunicorn_worker.BoundedDrainUvicornWorker`
against the same `docsgpt.asgi:asgi_app` target; see `docsgpt/Dockerfile` for
the full flag set.

Run the Celery worker, with the embedded beat scheduler (`-B`), in a separate
terminal:

```bash
celery -A docsgpt.app.celery worker -l INFO -B
```

`docsgpt worker` (or `python -m docsgpt worker`) runs the same thing: it adds
`-B` itself (`--no-beat` drops it) and picks the solo pool on macOS and Windows.

**Beat must run somewhere.** It fires scheduled agent runs, source syncs, background-job sweeps,
reconciliation, retention cleanups and the version check; without it they
silently never happen. Extra beat instances are safe (RedBeat holds a lock in
Redis). Celery rejects `-B` on Windows: drop it there and run
`celery -A docsgpt.app.celery beat -l INFO` (or `docsgpt beat`) next to the worker.

**The worker is required for retrieval, not optional.** `EMBEDDINGS_DELEGATE_TO_WORKER`
defaults on, so the API embeds each query by dispatching to the worker rather than
loading a model of its own — which keeps the API process around 285 MB instead of
about 660 MB. Without a worker consuming `EMBEDDINGS_QUEUE`, every search fails after
`EMBEDDINGS_DELEGATE_TIMEOUT`. To run the API on its own, either set
`EMBEDDINGS_DELEGATE_TO_WORKER=false` (loads the model in-process) or point
`EMBEDDINGS_BASE_URL` at an embeddings service.

On macOS, prefer the solo pool for Celery:

```bash
python -m celery -A docsgpt.app.celery worker -l INFO -B --pool=solo -X analytics
```

`-X analytics` keeps the conversation-analytics sweep, which holds a worker for
minutes, off the solo worker. With `DECISION_ANALYTICS_ENABLED` on, run
`docsgpt worker --analytics` (or `celery ... worker -Q analytics -n analytics@%h`)
next to it; `docsgpt worker` excludes the queue itself, and `docsgpt dev` starts
the analytics worker while the setting is on.

Note that `--pool=solo` costs roughly 350 ms per query embed against ~55 ms on the
default prefork pool — nearly all of it the solo worker picking the message up, not
the embedding itself. That only affects local dev; production runs prefork.

A bare worker (no `-Q`) consumes every configured queue, so one worker does the
whole job — app tasks, ingests, query embedding, and document parsing (the
`read_document` tool / workflow native-file parse) alike. Use `-Q` only to split load:
run the main worker with `-Q docsgpt`, a dedicated (e.g. GPU-enabled) parser worker
with `-Q parsing` for heavy OCR, `-Q embeddings` to keep query latency off the ingest
pool, and `-Q ingest` for whole-source jobs (`INGEST_QUEUE`: uploads, remote and
connector ingests, re-ingests, syncs, graph builds, wiki conversion). One of those can
hold a slot for hours, so on a shared worker they starve beat tasks; attachments and
single wiki-page re-embeds stay on `docsgpt`. `analytics` needs a consumer too
(`-Q analytics -c 1`, or listed in another worker's `-Q`). The ingest tasks parse
in-process; only `read_document` is routed to `parsing`. A worker started with an
explicit `-Q` list consumes only that list, so every queue must be covered by some
worker. When you split workers, keep `-B` on at least one of them.

### Frontend

Install dependencies only when needed, then run the dev server:

```bash
cd frontend
npm install --include=dev
npm run dev
```

### Docs site

```bash
cd docs
npm install
```

### Python / backend changes validation

```bash
ruff check .
python -m pytest
```

The suite needs the test dependencies (`uv sync` installs the `dev` group; pip users
install `tests/requirements.txt`). Coverage is off by default; CI passes `--cov=docsgpt`,
and `python -m pytest --cov=docsgpt --cov-report=html` gives a local report. DB-backed tests start a throwaway cluster through
`pytest-postgresql`, so the PostgreSQL server binaries (`pg_ctl`, `initdb`) must be
on `PATH` or reachable through `pg_config`; a running Postgres is not required.
DB tests share one database per worker and roll back through `pg_conn`; a test that
commits needs `@pytest.mark.fresh_db`, or it fails at teardown naming the tables it wrote.
Mark only tests that must commit (each one clones a database); `test_migration_*` files get it
automatically. Keep tests fast: patch sleeps and retry back-off and assert the attempt count,
rather than waiting them out. See CONTRIBUTING.md "Running the tests".

On **macOS**, run the suite with `KMP_DUPLICATE_LIB_OK=TRUE`:

```bash
KMP_DUPLICATE_LIB_OK=TRUE python -m pytest
```

`faiss-cpu` and `torch` each ship their own LLVM OpenMP runtime, and loading
both into one process makes `libomp.dylib` abort the interpreter
(`OMP: Error #15`). It is a macOS-only packaging clash, not a code fault: Linux
resolves both to `libgomp`, which tolerates duplicates, so CI (`ubuntu-latest`)
and the Docker images are unaffected. Without the variable, whether the run
aborts depends on which tests happen to load faiss and torch in the same
process, so a green run on one selection and an abort on another is expected.

### Frontend changes

```bash
cd frontend && npm run lint
cd frontend && npm test
cd frontend && npm run build
```

### Documentation changes

```bash
cd docs && npm run dates:check && npm run build
```

Read `docs/AGENTS.md` first. Leave the `lastUpdated` date of an existing page alone (a new
page gets today's date) and leave the generated files alone: the "Generated docs" workflow
updates both on `main` after the merge, and CI fails a pull request that changes them. For a
docs change a reader would not notice (a typo, wording polish), put `[keep-date]` in the pull
request title or in the subject line of every commit that changes the page, so the page keeps
its date; `docs/AGENTS.md` has the details.

If Vale is installed locally and you edited prose, also run:

```bash
vale .
```

## Repository map

- `docsgpt/`: Flask backend, API routes, agent logic, retrieval, parsing, security, storage, Celery worker, and WSGI entrypoints.
- `tests/`: backend unit/integration tests and test-only Python dependencies.
- `frontend/`: Vite + React + TypeScript application.
- `frontend/src/`: main UI code, including `components`, `conversation`, `hooks`, `locale`, `settings`, `upload`, and Redux store wiring in `store.ts`.
- `docs/`: separate documentation site built with Next.js/Fumadocs.
- `extensions/`: integrations and widgets — currently the Chatwoot webhook bridge and the React widget (published to npm as `docsgpt`). The Discord, Slack and Telegram bots live in their own repos (`arc53/discord-docsgpt-extension`, `arc53/slack-bot-docsgpt-extenstion`, `arc53/tg-bot-docsgpt-extenstion`); the old Chrome extension was removed and has no public successor.
- `deployment/`: Docker Compose variants and Kubernetes manifests.

## Coding rules

### Backend

- Follow PEP 8 and keep Python line length at or under 120 characters.
- Use type hints for function arguments and return values.
- Add Google-style docstrings to new or substantially changed functions and classes.
- Add or update tests under `tests/` for backend behavior changes.
- Keep changes narrow in `api`, `auth`, `security`, `parser`, `retriever`, and `storage` areas.

### Backend Abstractions

- LLM providers implement a common interface in `docsgpt/llm/` (add new providers by extending the base class).
- Vector stores are abstracted in `docsgpt/vectorstore/`.
- Parsers live in `docsgpt/parser/` and handle different document formats in the ingestion stage.
- Agents and tools are in `docsgpt/agents/` and `docsgpt/agents/tools/`.
- Celery setup/config lives in `docsgpt/celery_init.py` and `docsgpt/celeryconfig.py`.
- Settings and env vars are managed via Pydantic in `docsgpt/core/settings/` (one module per domain, composed into `Settings`). Every field needs a `description`. Don't regenerate the docs reference (`docs/content/Deploying/Settings-Reference.mdx`) in your branch: the "Generated docs" workflow (`.github/workflows/generated-docs.yml`) does it on `main` after the merge, and CI fails a pull request that changes the file.
- REST routes are documented from the flask-restx Swagger document; the snapshot `docs/data/swagger.json` is regenerated the same way, on `main` after the merge, so leave it out of your branch too.
- A curated MCP connector preset is one file, `docsgpt/connectors/presets/mcp/<name>.yaml` (see the README there). The docs' preset table is generated from those files after the merge.

### Frontend

- Follow the existing ESLint + Prettier setup.
- Prefer small, reusable functional components and hooks.
- If shared state must be added, use Redux rather than introducing a new global state library.
- Avoid broad UI refactors unless the task explicitly asks for them.
- Do not re-create components if we already have some in the app.
- Follow `frontend/DESIGN.md`: compose `components/ui/` parts and pick their look with props, use theme tokens, and
  keep typography, spacing, radius and motion on its roles.
- Every user-visible string, attributes included (`aria-label`, `label`, `placeholder`, `title`, `alt`), is a `t()`
  key in all eight locales under `frontend/src/locale/` (`de en es fr jp ru zh zh-TW`). Admin pages stay English.
  The files keep their keys sorted at every level: put a new key where its name goes, or run `npm run locale:sort`
  (the pre-commit hook does). `npm test` and CI fail on an unsorted file.

#### Icons

DocsGPT historically mixed three icon sources: `lucide-react`, inline SVG components, and
`.svg` assets loaded via `<img src=…>`. For new code:

1. **Prefer `lucide-react`** for standard UI affordances (close, chevron, search, trash,
   plus, etc.). It tokenizes via `currentColor`, ships tree-shaken icons, and the codebase
   already imports it in 30+ places. `<X className="size-4" />`, `<ChevronDown />`, etc.
2. **Use `assets/<name>.svg?react`** when you need a brand-specific or domain illustration
   that doesn't exist in lucide (the app logo, robot fallback, send arrow,
   etc.). Always set `fill="currentColor"` / `stroke="currentColor"` in the SVG file so
   consumers can theme via Tailwind text classes.
3. **Avoid `<img src={Asset}>` for new icons.** It blocks `currentColor` theming and
   forces dark-variant duplicates (the audit removed several orphan dark/purple/white
   variants in this branch). The pattern is acceptable for existing call sites — don't
   bulk-migrate without a reason.

One pre-existing dark-variant pair (`no-files`) is a hand-tuned multi-color illustration,
not a pure invert; it keeps its `-dark` companion file until a per-illustration refactor.

## PR readiness

Before opening a PR:

- run the relevant validation commands above
- confirm backend changes still work end-to-end after ingesting sample data when applicable
- clearly summarize user-visible behavior changes
- when the change alters a cap, a default or what a feature supports, update the `## Limits` section of that
  feature's docs page in the same PR (`docs/AGENTS.md`, "The Limits section")
- mention any config, dependency, or deployment implications
- Ask your user to attach a screenshot or a video to it