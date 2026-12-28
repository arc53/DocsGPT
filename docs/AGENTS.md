# AGENTS.md (docs site)

Guidance for coding agents working in `docs/`, the source of
[docs.docsgpt.cloud](https://docs.docsgpt.cloud). The repository-wide rules in `../AGENTS.md`
still apply; [README.md](README.md) explains the layout and how to run the site.

## Every page's frontmatter

Each page under `content/` opens with three fields, plus an optional sidebar label and an
optional [website link](#linking-to-the-website):

```yaml
---
title: GitHub Connector
sidebarTitle: 🔗 GitHub
description: One sentence on what the page covers; it becomes the meta description and the llms.txt note.
lastUpdated: 2026-10-01
---
```

`sidebarTitle` is the page's label in the sidebar and in `llms.txt`; without it the sidebar shows
`title`. The sidebar labels open with an emoji, the page titles don't.

### `lastUpdated`

`lastUpdated` is the date a reader would say the page last changed. It is shown at the
bottom of the page ("Last updated on …") and becomes the sitemap's `<lastmod>` and the
page's JSON-LD `dateModified`, so search engines and AI answer engines read it as a
freshness signal.

- **New pages** get today's date (`YYYY-MM-DD`).
- **Leave it alone on a page that already exists**, whatever you changed. The "Generated
  docs" workflow (`../.github/workflows/generated-docs.yml`) runs `scripts/sync-dates.mjs` on
  `main` after the merge and dates the page with the day its content changed. Only the body
  counts, and whitespace in it does not: a change to the frontmatter (`title`,
  `description`) or one that only reflows lines leaves the date alone by itself. Two pull
  requests that each bumped the same page used to conflict on this one line; `npm run
  dates:check` now fails a pull request that changes it.
- **For an edit a reader would not notice** (a typo, wording polish, a link target renamed
  across many pages), put `[keep-date]` in the pull request title, or in the subject line
  (the first line) of every commit that changes the page. A commit body does not count. With
  a squash merge of several commits only the pull request title counts: the squash commit's
  body lists every commit, so one commit's marker cannot speak for the rest. A rebase merge
  leaves no pull request title on `main`, so there only the commit subjects count.

`npm run dates:check` fails on a missing, malformed or future date, and in CI on a pull
request on an existing page whose date changed. On a pull request it also lists, as a notice
that never fails, each existing page whose body changed without the marker: the page will be
dated with the day of the merge. `npm run dates:check -- --base "$(git merge-base HEAD origin/main)"`
shows the same notices locally (it reads the commit subjects; set `PR_TITLE` to include the
title).

## Generated files

Don't change these in a pull request; CI fails if you do (`npm run generated:check -- --base origin/main` is the same check). The
"Generated docs" workflow rebuilds them on `main` after the merge and opens its own pull
request, which is the only place they change:

- `data/swagger.json` (`python -m docsgpt.api.reference --write`)
- `data/mcp-presets.json` (`python -m docsgpt.connectors.reference --write`, which also moves
  `content/Sources/Connectors/index.mdx`'s `lastUpdated` to today when the list changes)
- `content/Deploying/Settings-Reference.mdx` (`python -m docsgpt.core.settings.reference --write`)
- `public/llms.txt` (`npm run llms`)

The REST endpoint pages under `/API/endpoints/` are not files at all: `lib/openapi.js` and
`lib/source.js` build one page per endpoint from `data/swagger.json` during `npm run build`, so
they follow the snapshot. Their URLs come from the operation ids, so link to the overview,
`/API/endpoints`, rather than to one endpoint page.

If one shows up in your diff, restore it: `git checkout origin/main -- <file>`. Run a
command without `--write` (or `npm run llms -- --print`) to preview its output.

## Before you finish

From `docs/`:

```bash
npm test               # the docs scripts' own tests
npm run dates:check    # every page has a valid lastUpdated
npm run limits:check   # every feature page has its Limits section
npm run website:check  # every `website` link names a page www.docsgpt.cloud serves
npm run build          # fails on broken MDX
node scripts/check-links.mjs   # after the build: internal links and #anchors
```

- Adding a page: list it in its folder's `meta.js` `pages`, where it belongs in the sidebar (a
  page left out of `pages` is not shown).
- Adding a folder: give it a `meta.js` (`export default { title: '🧩 Name', pages: [...] }`, a
  plain object with no imports; `scripts/generate-llms.mjs` loads it as data) and list the
  folder in its parent's `pages`. Write sidebars as `meta.js` only, never `meta.json`: the
  llms.txt generator refuses any other format.
- Moving or deleting a page: add a permanent redirect from the old URL in
  `next.config.mjs`, and update the folder's `meta.js`. Never rename a page or a heading
  someone may link to without that redirect; the URL is the file path, case included.
- Prose follows the Vale rules in `../.github/styles`; run `vale --minAlertLevel=error docs`
  from the repository root when Vale is installed.

## Writing pages

The site is built with [Fumadocs](https://fumadocs.dev) (Fumadocs MDX, Fumadocs UI) on the
Next.js App Router. Its APIs may differ from what you remember; check
[its docs](https://fumadocs.dev/llms.txt) for anything not covered here. Pages use these
components without importing them (`mdx-components.jsx`):

- `<Callout type="info">` (also `warning`, `error`, `success`, `idea`), with an optional `title`.
- `<Tabs items={['React', 'HTML']}>` with one `<Tab>` per item, in order. Every tab's text
  stays in the page's HTML, so search engines and `#anchor` links reach it.
- `<Steps>` around `### Step` headings, which become numbered steps.
- `<Cards>` with `<Card title="…" href="/…" />`.
- A ` ```mermaid ` code block renders as a diagram.

Code blocks need a language Shiki knows (`dotenv`, not `env`); an unknown one fails the build.
Give a code block a caption with `title="file.yaml"` after the language. Keep headings unique
in a page where you can: a repeated heading gets `-1`, `-2` added to its anchor. `## Heading
[#custom-id]` sets an anchor explicitly.

## The Limits section

Every page that describes something DocsGPT does ends with one section headed exactly
`## Limits`. It is where a reader, a support answer or the website checks what a feature
does not do, so it has the same name and the same anchor (`#limits`) on every page. Don't
call it Limitations, Caveats, Known limitations or Scope, and don't add a second one
elsewhere in the page. Only a closing section of links (Related, Next steps, See also) may
come after it.

**Which pages.** Feature pages: the ones under `Agents/`, `Sources/`, `Tools/`, `Using/`,
`Models/` and `Extensions/`, the API pages that describe an interface (`agent-api`,
`openai-compatible`, `mcp-server`, `personal-access-tokens`, `realtime-events`, `webhooks`),
and the `Deploying/` pages about a feature an operator turns on (`Access-Control`,
`Usage-Quotas`, `OIDC-SSO`, `Observability`, `Sandbox`, `Vector-Stores`, `Air-Gapped`,
`Background-Jobs`). Pages that don't get one: install and setup guides, reference pages
(settings, CLI, REST), folder indexes that only list their pages, `Concepts/`, the
quickstart, the changelog, the upgrade notes, troubleshooting runbooks and
`Extensions/community`.
`scripts/check-limits.mjs` holds the list, and `npm run limits:check` fails on a feature
page with no such section, with one under another name, or with a section after it that is
not a closing list of links. A new page in a feature folder is checked without being listed, a
folder's `index.mdx` included: when the index only links to its pages, add it to `EXEMPT` in that
script.

**What goes in it.** A list, one limit per bullet, each a full sentence that still makes
sense when quoted alone (name the feature, not "it"):

- **What the feature does not do** that a reader could expect it to: "A monitor checks one
  call; it doesn't run a sequence of steps or an agent turn on each check."
- **Where it works and where it doesn't**: which vector stores, agent types (Classic,
  Agentic, Research, workflow), clients (web app, widget, chat bots, API) and kinds of
  install. Name both sides: "on pgvector, Qdrant and FAISS; not on Milvus, Elasticsearch or
  MongoDB".
- **Caps and defaults**: the number, the setting that changes it in backticks, and what
  happens at the cap (rejected, cut short, skipped, handed to a fallback). The bullet is
  enough: a settings table is optional. When a page has several operator settings and no
  table of them in its body, the list may be followed by one (columns `Setting`, `Default`,
  `Effect`). When the body has the table, link to it instead of repeating its rows.

On a page that covers several features, group the bullets under a bold lead-in or a `###`
heading named after the feature (never a second "Limits").

**What stays out.** Advice and best practice (they belong in the body), security guidance
(`Deploying/Security`), bugs (file an issue), and plans: write what the product does today,
not "not yet" or "coming soon".

**Say each limit once.** When the body already explains a limit, the bullet states it in a
line and links to that section. When another page owns it, link to that page's `#limits`.

**Check it against the code.** Write a limit only after reading the code or the setting
that enforces it, and give the default the code has, not the one another page quotes. A
pull request that changes a cap, a default or what a feature supports updates the page's
Limits section in the same change.

## Linking to the website

A docs page may link to the page of [www.docsgpt.cloud](https://www.docsgpt.cloud) that
presents the same feature, the way the website's pages link to the docs. The page names the
route in its frontmatter and the layout shows the link under the text ("On the DocsGPT
website: …", `components/WebsiteLink.jsx`):

```yaml
website: /product/agents
```

- **One link a page, and only to a real counterpart**: the website page on the feature the
  docs page documents, which as a rule already links to that docs page. A page with no
  counterpart (a reference, a runbook, the changelog) has no `website` field. Don't link to
  the comparison, solutions, pricing or contact pages, and don't add other website links in
  the body for the sake of search engines.
- **The route comes from `lib/website-pages.json`**, which lists each website page a docs
  page may name with the text of its link. To link to a website page that is not there, add
  it with link text that describes that page (its headline, not "learn more"). The build
  fails on a route the list does not hold.
- **`npm run website:check`** fails on such a route, on a field that isn't written on one
  line as above, on a listed route no page uses, and on a listed route missing from the
  website's sitemap, which is how a page renamed or removed there is noticed (the internal
  link check never sees these links). It fetches `https://www.docsgpt.cloud/sitemap.xml`;
  when that cannot be read it warns and checks the rest, and `-- --offline` skips the fetch.
- The field is frontmatter, so adding or changing it does not move the page's `lastUpdated`.

## Page metadata

`page-meta.js` builds each page's canonical URL, Open Graph and Twitter card, and JSON-LD
(`TechArticle` and `BreadcrumbList`; `WebSite` on the home page). The publisher and the product
in the JSON-LD carry the `@id`s www.docsgpt.cloud uses for them (`src/data/schema.ts` in its
repository); never change one side alone. `app/sitemap.js` serves
`/sitemap.xml` from every page, the REST endpoint pages included, `public/robots.txt` allows every crawler and points at
the sitemap, and `public/og/default.png` is the share image. They read only the
frontmatter above, so a page with a good `title`, `description` and an honest
`lastUpdated` needs nothing else.
