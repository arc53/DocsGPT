#!/usr/bin/env node
// Checks the `website:` frontmatter links from docs pages to www.docsgpt.cloud.
//
// A docs page may name the website page that presents the same feature
// (`website: /product/agents`); the page layout then links to it under the
// text (components/WebsiteLink.jsx). lib/website-pages.json lists the website
// pages a docs page may name, each with the text of its link. See
// docs/AGENTS.md, "Linking to the website".
//
// It fails when a page names a route the list does not hold, when the list
// holds a route no page names or one without link text, and when a listed
// route is missing from the website's sitemap: a page that was renamed or
// removed there. The internal link check never sees these links, so this is
// the only place they are checked. When the sitemap cannot be read it says so
// and checks the rest.
//
//   node scripts/check-website.mjs             check the pages, the list and the live sitemap
//   node scripts/check-website.mjs --offline   leave the website's sitemap out

import { readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const DOCS_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const CONTENT_DIR = join(DOCS_ROOT, 'content');
const CATALOGUE_FILE = join(DOCS_ROOT, 'lib', 'website-pages.json');
const CATALOGUE_NAME = 'lib/website-pages.json';
export const WEBSITE = 'https://www.docsgpt.cloud';
const SITEMAP = `${WEBSITE}/sitemap.xml`;

const PAGE_RE = /\.mdx?$/;
const FRONTMATTER_RE = /^---\r?\n([\s\S]*?\r?\n)?---/;
const KEY_RE = /^(['"]?)website\1[ \t]*:/m;
// The key and the route on one line, each quoted or not; a YAML comment may follow the route.
const FIELD_RE = /^(['"]?)website\1[ \t]*:[ \t]*(['"]?)(\S*?)\2(?:[ \t]+#.*)?[ \t]*$/m;
// A website route: "/product/agents", no host, no trailing slash, no query.
const ROUTE_RE = /^\/[a-z0-9-]+(\/[a-z0-9-]+)*$/;

/**
 * Reads a page's `website` frontmatter field.
 *
 * @param {string} text The page's source.
 * @returns {string | undefined} The route, undefined when the page has no such field, or an empty string when the
 *   field is not a route on one line. YAML has more ways to write a value than this reads, so those fail the check.
 */
export function readWebsite(text) {
  const block = text?.match(FRONTMATTER_RE)?.[1] ?? '';
  return KEY_RE.test(block) ? (block.match(FIELD_RE)?.[3] ?? '') : undefined;
}

/**
 * Lists every `<loc>` of a sitemap or a sitemap index.
 *
 * @param {string} xml The file's text.
 * @returns {string[]} The URLs, in order.
 */
export function sitemapLocations(xml) {
  return [...xml.matchAll(/<loc>\s*([^<\s]+)\s*<\/loc>/g)].map((match) => match[1]);
}

/**
 * Reads the website's routes from a sitemap, leaving out a page on another origin: the docs link to `WEBSITE` only.
 *
 * @param {string} xml The sitemap's text.
 * @returns {Set<string>} The paths, "/" for the home page and no trailing slash elsewhere.
 */
export function sitemapRoutes(xml) {
  const urls = sitemapLocations(xml)
    .map((loc) => new URL(loc))
    .filter(({ origin }) => origin === WEBSITE);
  return new Set(urls.map(({ pathname }) => pathname.replace(/(.)\/$/, '$1')));
}

/**
 * Says what is wrong with the pages' website links and the list they come from.
 *
 * @param {object} args
 * @param {{ page: string, website: string | undefined }[]} args.pages Each page with its `website` field.
 * @param {Record<string, string>} args.catalogue The listed routes, each with its link text.
 * @param {Set<string>} [args.live] The routes the website's sitemap lists; left out when it was not read.
 * @returns {string[]} The problems, none when everything agrees.
 */
export function websiteProblems({ pages, catalogue, live }) {
  const problems = [];
  const used = new Set();
  for (const { page, website } of pages) {
    if (website === undefined) continue;
    if (!website) {
      problems.push(
        `content/${page} has a \`website\` field without a route on one line, such as \`website: /deploy\`.`,
      );
      continue;
    }
    used.add(website);
    if (!Object.hasOwn(catalogue, website)) {
      problems.push(
        `content/${page} has website "${website}", which ${CATALOGUE_NAME} does not list. ` +
          'Use a route from the list, or add the website page to it with its link text.',
      );
    }
  }
  for (const [route, text] of Object.entries(catalogue)) {
    if (!ROUTE_RE.test(route)) {
      problems.push(`${CATALOGUE_NAME}: "${route}" is not a website route such as "/product/agents".`);
      continue;
    }
    if (typeof text !== 'string' || !text.trim()) {
      problems.push(`${CATALOGUE_NAME}: "${route}" has no link text.`);
    }
    if (!used.has(route)) {
      problems.push(`${CATALOGUE_NAME}: no page has website "${route}". Remove it from the list.`);
    }
    if (live && !live.has(route)) {
      problems.push(
        `${CATALOGUE_NAME}: "${route}" is not in the sitemap of ${WEBSITE}. ` +
          'The page was renamed or removed: point the docs pages at its new route, or drop the link.',
      );
    }
  }
  return problems;
}

/**
 * Lists every page file under a folder.
 *
 * @param {string} dir Absolute folder path.
 * @returns {string[]} Absolute page paths.
 */
function listPages(dir) {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return listPages(path);
    return PAGE_RE.test(name) ? [path] : [];
  });
}

/**
 * Fetches a URL's text. A redirect is not followed, since it could lead to another origin.
 *
 * @param {string} url The URL.
 * @param {AbortSignal} [signal] Ends the request early.
 * @returns {Promise<string>} The body; it throws on a failed request, a redirect or an error status.
 */
export async function fetchText(url, signal) {
  const response = await fetch(url, {
    redirect: 'manual',
    signal,
    headers: { 'User-Agent': 'docs-link-check' },
  });
  if (!response.ok) throw new Error(`${url} answered ${response.status}`);
  return response.text();
}

/**
 * Makes sure a sitemap or a sitemap index arrived whole and every entry's URL was read, so that a route missing from
 * it means a missing page.
 *
 * @param {string} url Where the text came from; the error names it.
 * @param {string} xml The text.
 * @param {string} root The root element, `urlset` or `sitemapindex`.
 * @param {string} entry The element each entry is, `url` or `sitemap`.
 * @returns {string} The text; it throws when an entry could be missing.
 */
function whole(url, xml, root, entry) {
  if (!new RegExp(`<${root}[\\s>]`).test(xml) || !xml.includes(`</${root}>`)) throw new Error(`${url} is not a sitemap`);
  const entries = xml.split(new RegExp(`<${entry}[\\s>]`)).slice(1);
  if (entries.some((text) => sitemapLocations(text).length !== 1)) {
    throw new Error(`${url} has entries without a readable URL`);
  }
  return xml;
}

/**
 * Reads the routes the website serves, from its sitemap index and the sitemaps it names.
 *
 * @param {number} [limit] Milliseconds all the requests may take together, so a slow website can't hold up the job.
 * @returns {Promise<Set<string>>} The routes; it throws when the time is up or a sitemap can't be read.
 */
export async function liveRoutes(limit = 30_000) {
  const signal = AbortSignal.timeout(limit);
  const root = await fetchText(SITEMAP, signal);
  if (!root.includes('<sitemapindex')) return sitemapRoutes(whole(SITEMAP, root, 'urlset', 'url'));
  const routes = new Set();
  for (const loc of sitemapLocations(whole(SITEMAP, root, 'sitemapindex', 'sitemap'))) {
    // Only the website's own sitemaps: the index is fetched text, not a list to follow anywhere.
    if (new URL(loc).origin !== WEBSITE) throw new Error(`${loc} is on another origin`);
    const xml = whole(loc, await fetchText(loc, signal), 'urlset', 'url');
    for (const route of sitemapRoutes(xml)) routes.add(route);
  }
  return routes;
}

async function main() {
  const offline = process.argv.includes('--offline');
  const catalogue = JSON.parse(readFileSync(CATALOGUE_FILE, 'utf8'));
  const pages = listPages(CONTENT_DIR).map((path) => ({
    page: relative(CONTENT_DIR, path).split(sep).join('/'),
    website: readWebsite(readFileSync(path, 'utf8')),
  }));

  let live;
  if (!offline) {
    try {
      live = await liveRoutes();
      if (!live.size) throw new Error(`${SITEMAP} lists no pages`);
    } catch (error) {
      live = undefined;
      const note = `could not read ${SITEMAP} (${error.message}); the website routes were not checked against it.`;
      console.log(process.env.GITHUB_ACTIONS ? `::warning::${note}` : `warning: ${note}`);
    }
  }

  const problems = websiteProblems({ pages, catalogue, live });
  if (problems.length) {
    for (const problem of problems) console.error(problem);
    process.exit(1);
  }
  const linked = pages.filter(({ website }) => website !== undefined).length;
  const routes = Object.keys(catalogue).length;
  console.log(
    `${linked} pages link to ${routes} website pages` + (live ? `, all in the sitemap of ${WEBSITE}.` : '.'),
  );
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  await main();
}
